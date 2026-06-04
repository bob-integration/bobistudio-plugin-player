# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Player plugin (broadcast) — reads a media file/URL/playlist with ffmpeg and
# PRODUCES a video shm (YUV) + audio shm (s24le 8ch) in the exact MXL ring format
# consumed by streamer / mixer / color_corrector.
#
# v0.5.0 : transport broadcast — live position/duration, variable speed, In/Out
#   sub-clip + range loop, playlist/rundown with auto-advance, 8ch VU meters +
#   per-channel mute/solo/gain (hot), end actions (freeze/black/loop/next),
#   scrub thumbnails (:8082/thumb). v0.4.0 was a plain file player.
#
# This whole file is a str.format() TEMPLATE: the ONLY placeholders are config,
# hostname, plugin_version (in single braces). EVERY other literal brace MUST be
# doubled, or str.format will try to interpret it as a field.
# ─────────────────────────────────────────────────────────────────────────────
import os, mmap, struct, time, json, signal, threading, subprocess
from http.server import HTTPServer, BaseHTTPRequestHandler

try:
    import numpy as _np
except Exception:
    _np = None

CONFIG         = {config}            # dict injected at deploy
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"
PLAYLIST_DIR = os.path.join(MEDIA_ROOT, "Playlist")   # export/import des playlists (.json)
WIDTH      = int(CONFIG.get("width") or 1280)
HEIGHT     = int(CONFIG.get("height") or 720)
FPS        = int(round(float(CONFIG.get("fps") or 25))) or 25

# ─── shm formats (must match the MXL pipeline exactly) ───────────────────────
CHROMA = str(CONFIG.get("chroma") or "422")
# Profondeur shm 8/10/12 bits : 8 = 1 octet/échantillon (uint8) ; 10/12 = 2 octets LE (uint16).
BIT_DEPTH = int(CONFIG.get("bit_depth") or 8)
_DEEP = BIT_DEPTH >= 10
_BPS  = 2 if _DEEP else 1
_BLACK_B = (16 << (BIT_DEPTH - 8)).to_bytes(_BPS, "little")    # Y noir (16 / 64 / 256) LE
_NEUT_B  = (1 << (BIT_DEPTH - 1)).to_bytes(_BPS, "little")     # U/V neutre (128 / 512 / 2048) LE
_CW = {{"420": 2, "422": 2, "444": 1}}.get(CHROMA, 2)   # diviseur largeur chroma
_CH = {{"420": 2, "422": 1, "444": 1}}.get(CHROMA, 1)   # diviseur hauteur chroma
PIX_FMT = ({{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(CHROMA, "yuv422p")
           + (("12le" if BIT_DEPTH >= 12 else "10le") if _DEEP else ""))
UV_W = WIDTH // _CW
UV_H = HEIGHT // _CH
V_HEADER_SIZE = 64
V_RING_SIZE   = CONFIG.get("shm_video_ring", 10)
Y_SIZE        = WIDTH * HEIGHT * _BPS
UV_SIZE       = UV_W * UV_H * _BPS
V_FRAME_SIZE  = Y_SIZE + 2 * UV_SIZE
V_TOTAL_SIZE  = V_HEADER_SIZE + V_RING_SIZE * V_FRAME_SIZE

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_HEADER_SIZE = 64
A_RING_SIZE   = CONFIG.get("shm_audio_ring", 100)
A_SPMS        = A_SAMPLE_RATE // 1000                  # samples per ms per channel (48)
A_CHUNK_SIZE  = A_SPMS * A_CHANNELS * 3                # 1152 (1 ms s24le 8ch)
A_TOTAL_SIZE  = A_HEADER_SIZE + A_RING_SIZE * A_CHUNK_SIZE

VIDEO_SHM = HOSTNAME
AUDIO_SHM = HOSTNAME + "_audio"

def _norm_speed(v):
    try: v = float(v)
    except Exception: v = 1.0
    if v < 0.25: v = 0.25
    if v > 4.0:  v = 4.0
    return round(v, 3)

def _as_bool(v, default=False):
    # bool("False") == True : parse explicite des chaînes venues de CONFIG.
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)

def _pl_item(x):
    """Normalise une entrée de playlist en objet enrichi. Accepte un chemin (str, rétrocompat)
    ou un dict {{file, in, out, loop, pause}}."""
    def _num(v):
        if v in (None, ""): return None
        try: return max(0.0, float(v))
        except Exception: return None
    if isinstance(x, dict):
        return {{"file": str(x.get("file") or "").strip(),
                 "in": _num(x.get("in")), "out": _num(x.get("out")),
                 "loop": _as_bool(x.get("loop")),
                 "pause": _as_bool(x.get("pause"))}}
    return {{"file": str(x or "").strip(), "in": None, "out": None,
             "loop": False, "pause": False}}

# ─── runtime state ───────────────────────────────────────────────────────────
state_lock = threading.Lock()
state = {{
    "file":       CONFIG.get("file") or "",
    "loop":       _as_bool(CONFIG.get("loop"), default=True),    # clip loop (seamless)
    "paused":     False,
    "seek":       0.0,        # start offset (seconds) for the next (re)spawn
    "gen":        0,          # bumped on every (re)spawn -> feeders resync
    "cue":        False,      # cue : afficher la 1re image puis se figer dessus
    "speed":      _norm_speed(CONFIG.get("speed", 1.0)),
    "in_point":   None,       # sub-clip mark in (s) or None
    "out_point":  None,       # sub-clip mark out (s) or None
    "range_loop": False,      # loop within [in,out]
    "playlist":   [_pl_item(x) for x in (CONFIG.get("playlist") or [])],
    "pl_index":   -1,         # current playlist index, -1 = manual (no playlist)
    "pl_auto":    _as_bool(CONFIG.get("pl_auto"), default=True),  # auto-advance on EOF
    "pl_loop":    _as_bool(CONFIG.get("pl_loop"), default=False), # loop the whole playlist
    "end_action": str(CONFIG.get("end_action") or "freeze"),  # freeze|black|loop|next
    "audio":      {{"mute": [False]*A_CHANNELS,
                    "solo": [False]*A_CHANNELS,
                    "gain": [1.0]*A_CHANNELS}},
    "_base":      0.0,        # seek value used at last (re)spawn (position origin)
    "_eof_gen":   -1,         # last generation for which EOF was already handled
}}
procs = {{"video": None, "audio": None, "gen": -1}}
metrics_lock = threading.Lock()
metrics = {{"fps": 0.0, "frame_index": 0, "playing": False,
            "video_max_gap_ms": 0.0, "source": None, "format_warning": "",
            "duration": 0.0, "position": 0.0, "eof": False,
            "levels": [0.0]*A_CHANNELS,
            "plugin_version": PLUGIN_VERSION}}

# durée probée, mémorisée par chemin résolu (évite de reprober à chaque restart).
_dur_cache = {{}}
_dur_lock = threading.Lock()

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
    """Liste les fichiers média sous MEDIA_ROOT (récursif), chemins relatifs + taille."""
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


# ─── export/import de playlists (dossier MEDIA_ROOT/Playlist) ────────────────
def _safe_list_name(name):
    """Nom de fichier playlist sûr (anti path-traversal) : basename seul, extension .json."""
    base = os.path.basename(str(name or "").strip())
    if not base or base in (".", ".."):
        return None
    if not base.lower().endswith(".json"):
        base += ".json"
    return base

def _list_playlists():
    """Playlists .json disponibles sous MEDIA_ROOT/Playlist : [{{name, items, mtime}}]."""
    out = []
    try:
        for fn in sorted(os.listdir(PLAYLIST_DIR)):
            if not fn.lower().endswith(".json"):
                continue
            full = os.path.join(PLAYLIST_DIR, fn)
            n = 0
            try:
                with open(full, encoding="utf-8") as f:
                    data = json.load(f)
                items = data.get("items") if isinstance(data, dict) else data
                n = len(items or [])
            except Exception:
                pass
            try: mt = int(os.path.getmtime(full))
            except Exception: mt = 0
            out.append({{"name": fn[:-5], "file": fn, "items": n, "mtime": mt}})
    except Exception:
        pass
    return out

def _save_playlist(name):
    """Écrit la playlist courante dans MEDIA_ROOT/Playlist/<name>.json."""
    fn = _safe_list_name(name)
    if not fn:
        return None, "nom invalide"
    try:
        os.makedirs(PLAYLIST_DIR, exist_ok=True)
        with state_lock:
            items = [{{"file": it["file"], "in": it.get("in"), "out": it.get("out"),
                      "loop": bool(it.get("loop")), "pause": bool(it.get("pause"))}}
                     for it in state["playlist"]]
        with open(os.path.join(PLAYLIST_DIR, fn), "w", encoding="utf-8") as f:
            json.dump({{"name": fn[:-5], "version": 1, "items": items}}, f, ensure_ascii=False, indent=1)
        return fn[:-5], None
    except Exception as e:
        return None, str(e)

def _load_playlist(name):
    """Charge MEDIA_ROOT/Playlist/<name>.json dans l'état (remplace la playlist)."""
    fn = _safe_list_name(name)
    if not fn:
        return None, "nom invalide"
    full = os.path.join(PLAYLIST_DIR, fn)
    if not os.path.isfile(full):
        return None, "playlist introuvable"
    try:
        with open(full, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("items") if isinstance(data, dict) else data
        items = [_pl_item(x) for x in (raw or [])]
        items = [it for it in items if it["file"]]
        with state_lock:
            state["playlist"] = items
            state["pl_index"] = -1
        threading.Thread(target=_probe_playlist_durations, daemon=True).start()
        return items, None
    except Exception as e:
        return None, str(e)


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


# ─── probe source format + duration (diagnostic CPU scaling, timeline) ────────
def _probe(path):
    """ffprobe : 1re piste vidéo (w/h/fps) + durée du conteneur. Best-effort, timeout court."""
    if not path:
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,r_frame_rate", "-show_entries", "format=duration",
             "-of", "json", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        info = json.loads(out.stdout.decode("utf-8", "replace") or "{{}}")
        st = (info.get("streams") or [None])[0]
        dur = 0.0
        try: dur = float((info.get("format") or {{}}).get("duration") or 0.0)
        except Exception: dur = 0.0
        if not st:
            return {{"width": 0, "height": 0, "fps": 0.0, "duration": dur}}
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        num, _, den = (st.get("r_frame_rate") or "0/1").partition("/")
        fps = (float(num) / float(den)) if float(den or 0) else 0.0
        return {{"width": w, "height": h, "fps": round(fps, 3), "duration": dur}}
    except Exception:
        return None

def _duration(path):
    """Durée (s) du média, mémorisée par chemin. 0 = inconnue (URL live, audio-only…)."""
    if not path:
        return 0.0
    with _dur_lock:
        if path in _dur_cache:
            return _dur_cache[path]
    info = _probe(path)
    d = float((info or {{}}).get("duration") or 0.0)
    with _dur_lock:
        _dur_cache[path] = d
    return d

def _dur_cached(path):
    """Durée déjà mémorisée pour ce chemin, sans prober (0.0 si inconnue). Pour /state
    (jamais bloquant). Le probe réel est fait en tâche de fond par _probe_playlist_durations."""
    if not path:
        return 0.0
    with _dur_lock:
        return _dur_cache.get(path, 0.0)

def _probe_playlist_durations():
    """Probe (en tâche de fond) la durée de chaque clip de la playlist → _dur_cache.
    Appelé quand la playlist change ; /state lit ensuite le cache sans bloquer."""
    with state_lock:
        paths = [_resolve_path(it["file"]) for it in state["playlist"] if it.get("file")]
    for p in paths:
        with _dur_lock:
            known = p in _dur_cache
        if not known:
            _duration(p)   # probe + cache

def _update_source_format(f):
    """Compare le format natif de la source à la sortie configurée (scale CPU) + publie
    la durée pour la timeline."""
    path = _resolve_path(f) if f else ""
    src = _probe(path) if path else None
    warn = ""
    dur = 0.0
    if src:
        dur = float(src.get("duration") or 0.0)
        with _dur_lock:
            _dur_cache[path] = dur
        if src.get("width") and src.get("height"):
            diffs = []
            if (src["width"], src["height"]) != (WIDTH, HEIGHT):
                diffs.append("résolution %dx%d → %dx%d" % (src["width"], src["height"], WIDTH, HEIGHT))
            if src.get("fps") and abs(src["fps"] - FPS) > 0.05:
                diffs.append("cadence %g → %d fps" % (src["fps"], FPS))
            if diffs:
                warn = "Source réencadrée (scale CPU) : " + " · ".join(diffs)
    with metrics_lock:
        metrics["source"] = src
        metrics["format_warning"] = warn
        metrics["duration"] = dur


# ─── audio helpers (numpy) : decode s24be 8ch, gain/mute/solo, VU levels ──────
# Pipeline MXL audio = BIG-ENDIAN wire-native (s24be) : le shm porte les octets du fil 2110-30.
def _decode_s24be(buf):
    """bytes s24be interleaved 8ch -> numpy int32 array shape (n, 8). None si numpy absent."""
    if _np is None or not buf:
        return None
    raw = _np.frombuffer(buf, dtype=_np.uint8)
    n3 = (raw.size // 3) * 3
    if n3 == 0:
        return None
    raw = raw[:n3].reshape(-1, 3)
    # 24-bit BE signed -> int32 : octets [hi,mid,lo] dans un mot big-endian, puis >>8 (sign-extend)
    out = _np.zeros((raw.shape[0], 4), dtype=_np.uint8)
    out[:, :3] = raw
    vals = out.view(">i4").reshape(-1) >> 8
    ch = vals.size // A_CHANNELS
    if ch == 0:
        return None
    return vals[:ch * A_CHANNELS].reshape(ch, A_CHANNELS)

def _encode_s24be(arr):
    """numpy int32 (n,8) -> bytes s24be interleaved."""
    a = _np.clip(arr, -(2**23), 2**23 - 1).astype(">i4")
    b = a.view("uint8").reshape(-1, 4)[:, 1:]   # octets [hi,mid,lo] = les 3 de poids fort du mot BE
    return b.tobytes()

def _audio_factors():
    """Vecteur de gain (8,) appliqué par canal : gain * mute * solo. solo actif sur ≥1 canal
    => seuls les canaux solo sont audibles."""
    with state_lock:
        au = state["audio"]
        mute = list(au["mute"]); solo = list(au["solo"]); gain = list(au["gain"])
    any_solo = any(solo)
    f = []
    for c in range(A_CHANNELS):
        g = float(gain[c]) if c < len(gain) else 1.0
        if mute[c]: g = 0.0
        if any_solo and not solo[c]: g = 0.0
        f.append(g)
    return f


# ─── ffmpeg lifecycle ─────────────────────────────────────────────────────────
def _atempo_chain(speed):
    """atempo n'accepte que 0.5..2.0 ; décompose un facteur arbitraire en produit valide."""
    s = speed
    parts = []
    while s > 2.0:
        parts.append(2.0); s /= 2.0
    while s < 0.5:
        parts.append(0.5); s /= 0.5
    parts.append(round(s, 4))
    return ",".join("atempo=%g" % p for p in parts)

def _spawn(kind, f, loop, seek, speed):
    """ffmpeg produisant rawvideo (kind='video') OU s24le 8ch (kind='audio'). DEUX process
    indépendants, chacun cadencé par son propre `-re` → pacing temps réel sans couplage."""
    path = _resolve_path(f)
    if not path:
        return None
    pre = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re"]
    if loop:
        pre += ["-stream_loop", "-1"]
    if seek and seek > 0:
        pre += ["-ss", str(float(seek))]
    pre += ["-i", path]
    # sous-clip : -to borne la fin (relatif au -ss déjà appliqué via -copyts off par défaut)
    with state_lock:
        ip, op = state["in_point"], state["out_point"]
    if op is not None and (ip is None or op > (ip or 0)):
        # durée de lecture = out - max(in, seek)
        dur = op - max(ip or 0.0, seek or 0.0)
        if dur > 0:
            pre += ["-t", str(round(dur, 3))]
    spd = _norm_speed(speed)
    if kind == "video":
        vf = "scale=%d:%d" % (WIDTH, HEIGHT)
        if abs(spd - 1.0) > 1e-3:
            vf = "setpts=PTS/%g," % spd + vf
        cmd = pre + ["-an", "-vf", vf, "-r", str(FPS),
                     "-pix_fmt", PIX_FMT, "-f", "rawvideo", "pipe:1"]
    else:
        af = []
        if abs(spd - 1.0) > 1e-3:
            af = ["-af", _atempo_chain(spd)]
        cmd = pre + ["-vn"] + af + ["-f", "s24be", "-ar", str(A_SAMPLE_RATE),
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
        f, loop, seek, speed = state["file"], state["loop"], state["seek"], state["speed"]
        # sous-clip ou playlist => pas de stream_loop seamless (on gère l'EOF nous-mêmes)
        if state["out_point"] is not None or (state["pl_index"] >= 0 and state["playlist"]):
            loop = False
        state["gen"] += 1
        gen = state["gen"]
        state["_base"] = float(seek or 0.0)
    _kill(procs["video"]); _kill(procs["audio"])
    procs["video"] = _spawn("video", f, loop, seek, speed)
    procs["audio"] = _spawn("audio", f, loop, seek, speed)
    procs["gen"] = gen
    with metrics_lock:
        metrics["eof"] = False
        metrics["position"] = float(seek or 0.0)
    _update_source_format(f)
    print("player restart gen=%d file=%r loop=%s seek=%s speed=%s" % (gen, f, loop, seek, speed))


def _handle_eof(gen):
    """Décide l'action de fin de média (appelé une seule fois par génération depuis le feeder)."""
    action = None
    with state_lock:
        if state["gen"] != gen or state["_eof_gen"] == gen:
            return
        state["_eof_gen"] = gen
        pl = state["playlist"]; idx = state["pl_index"]
        cur_item = pl[idx] if (0 <= idx < len(pl)) else None
        if cur_item and cur_item.get("loop"):
            # loop par clip : reboucle ce clip (sur son point In) au lieu d'enchaîner.
            state["seek"] = cur_item.get("in") or 0.0
            state["paused"] = False
            action = "restart"
        elif idx >= 0 and state["pl_auto"] and pl and cur_item and cur_item.get("pause"):
            # Pause fin de clip : freeze sur la dernière image sans avancer
            state["paused"] = True
            action = "freeze"
        elif idx >= 0 and state["pl_auto"] and pl:
            nxt = idx + 1
            if nxt >= len(pl):
                nxt = 0 if state["pl_loop"] else None
            if nxt is not None:
                it = pl[nxt]
                state["pl_index"] = nxt
                state["file"] = it["file"]
                state["in_point"] = it.get("in"); state["out_point"] = it.get("out")
                state["seek"] = it.get("in") or 0.0
                state["paused"] = False
                action = "restart"
            else:
                action = state["end_action"]
        elif state["in_point"] is not None and state["out_point"] is not None and state["range_loop"]:
            state["seek"] = state["in_point"] or 0.0
            state["paused"] = False
            action = "restart"
        else:
            action = state["end_action"]
        if action == "loop":
            state["seek"] = (state["in_point"] or 0.0)
            state["paused"] = False
            action = "restart"
    with metrics_lock:
        metrics["eof"] = True
        metrics["playing"] = False
        metrics["fps"] = 0.0
    if action == "restart":
        restart()
    # freeze : ne rien faire (le feeder tient la dernière image, paused implicite)
    # black  : le feeder écrit une image noire (flag lu via metrics["eof"] + end_action)


# ─── feeders ──────────────────────────────────────────────────────────────────
EMPTY_FRAME = _BLACK_B * (WIDTH * HEIGHT) + _NEUT_B * (2 * UV_W * UV_H)
SILENCE     = bytes(A_CHUNK_SIZE)

def video_feeder():
    f_out, shm = _open_out("/dev/shm/" + VIDEO_SHM, V_TOTAL_SIZE)
    idx = 1
    win_cnt = 0                 # fps sur fenêtre glissante (~1s)
    win_start = time.time()
    last_frame = EMPTY_FRAME
    last_write_t = time.time()
    win_max_gap = 0.0
    cur_gen = -1
    play_frames = 0             # frames écrites depuis le dernier (re)spawn (pour la position)
    while True:
        if bus_error.is_set():
            bus_error.clear()
            try: shm.close(); f_out.close()
            except Exception: pass
            time.sleep(1)
            f_out, shm = _open_out("/dev/shm/" + VIDEO_SHM, V_TOTAL_SIZE)
        if procs["gen"] != cur_gen:          # (re)spawn détecté -> resync compteur position
            cur_gen = procs["gen"]; play_frames = 0
        with state_lock:
            paused = state["paused"]
            base = state["_base"]; speed = state["speed"]; end_action = state["end_action"]
        with metrics_lock:
            dur = metrics["duration"]
        p = procs["video"]
        if not paused and p is not None and p.stdout is not None:
            buf = p.stdout.read(V_FRAME_SIZE)
            if buf and len(buf) == V_FRAME_SIZE:
                last_frame = buf
                now2 = time.time()
                gap = now2 - last_write_t; last_write_t = now2
                if gap > win_max_gap: win_max_gap = gap
                _write_video(shm, buf, idx); idx += 1
                win_cnt += 1; play_frames += 1
                pos = base + (play_frames / float(FPS)) * speed
                if dur > 0:
                    pos = pos % dur if pos > dur else pos
                el = now2 - win_start
                upd = el >= 1.0
                with metrics_lock:
                    metrics["playing"] = True
                    metrics["frame_index"] = idx
                    metrics["position"] = round(pos, 2)
                    if upd:
                        metrics["fps"] = round(win_cnt / el, 1)
                        metrics["video_max_gap_ms"] = round(win_max_gap * 1000, 1)
                if upd:
                    win_cnt = 0; win_start = time.time(); win_max_gap = 0.0
                with state_lock:
                    if state.get("cue"):
                        state["cue"] = False; state["paused"] = True
                continue
            else:
                # EOF (no seamless loop) -> action de fin
                with metrics_lock:
                    metrics["playing"] = False
                    metrics["fps"] = 0.0
                win_cnt = 0; win_start = time.time()
                _handle_eof(cur_gen)
                # Si _handle_eof n'a pas relancé (freeze/black), on continue à rafraîchir
                # l'en-tête shm à la cadence pour garder les consommateurs en vie : dernière
                # image (freeze) ou image noire (black).
                if procs["gen"] == cur_gen:
                    with state_lock: ea = state["end_action"]
                    frame = EMPTY_FRAME if ea == "black" else last_frame
                    _write_video(shm, frame, idx); idx += 1
                    last_frame = frame
                    time.sleep(1.0 / FPS)
                else:
                    time.sleep(0.02)
        else:
            # paused / no source : keep refreshing the header so consumers stay alive
            with state_lock: ea = state["end_action"]
            with metrics_lock: eof = metrics["eof"]
            frame = EMPTY_FRAME if (eof and ea == "black") else last_frame
            _write_video(shm, frame, idx); idx += 1
            with metrics_lock:
                metrics["playing"] = False
                metrics["fps"] = 0.0
            win_cnt = 0; win_start = time.time()
            time.sleep(1.0 / FPS)

def audio_feeder():
    """Thread lisant le ffmpeg audio dédié → shm audio. Applique gain/mute/solo à chaud (numpy)
    et publie les niveaux VU 8ch. Silence si pas de flux. Indépendant de la vidéo."""
    f_out, shm = _open_out("/dev/shm/" + AUDIO_SHM, A_TOTAL_SIZE)
    ci = 1
    peak = [0.0] * A_CHANNELS         # accumulateur VU (peak abs normalisé) sur fenêtre
    last_vu = time.time()
    FULL = float(2 ** 23)
    while True:
        if bus_error.is_set():
            time.sleep(0.2)
        with state_lock:
            paused = state["paused"]
        p = procs["audio"]
        if not paused and p is not None and p.stdout is not None:
            buf = p.stdout.read(A_CHUNK_SIZE)
            if buf and len(buf) == A_CHUNK_SIZE:
                arr = _decode_s24be(buf)
                if arr is not None:
                    factors = _audio_factors()
                    if any(abs(g - 1.0) > 1e-3 for g in factors):
                        arr = (arr.astype("float64") * _np.array(factors)).astype("int64")
                        buf = _encode_s24be(arr)
                    # VU : peak abs par canal
                    mx = _np.abs(arr).max(axis=0) if arr.shape[0] else _np.zeros(A_CHANNELS)
                    for c in range(min(A_CHANNELS, mx.shape[0])):
                        v = float(mx[c]) / FULL
                        if v > peak[c]: peak[c] = v
                _write_audio(shm, buf, ci); ci += 1
                now = time.time()
                if now - last_vu >= 0.08:     # publie ~12 Hz, puis décroissance (peak hold)
                    with metrics_lock:
                        metrics["levels"] = [round(x, 4) for x in peak]
                    peak = [x * 0.6 for x in peak]
                    last_vu = now
                continue
            time.sleep(0.01)
        else:
            _write_audio(shm, SILENCE, ci); ci += 1
            now = time.time()
            if now - last_vu >= 0.2:
                with metrics_lock: metrics["levels"] = [0.0] * A_CHANNELS
                peak = [0.0] * A_CHANNELS; last_vu = now
            time.sleep(0.001)


# ─── scrub thumbnail (binaire JPEG via le proxy plugin) ───────────────────────
def _thumbnail(f, t):
    """1 vignette JPEG 160x90 à l'instant t (s) du média. None si échec."""
    path = _resolve_path(f)
    if not path:
        return None
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(max(0.0, float(t))),
             "-i", path, "-frames:v", "1", "-vf", "scale=160:-2", "-f", "mjpeg", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        data = out.stdout
        return data or None
    except Exception:
        return None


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
    def _qs(self):
        from urllib.parse import urlparse, parse_qs
        return parse_qs(urlparse(self.path).query)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/state":
            with state_lock: s = dict(state)
            with metrics_lock: m = dict(metrics)
            # playlist enrichie : durée (cache) par clip pour les colonnes TC/Antenne
            pl_out = []
            for it in s["playlist"]:
                d = _dur_cached(_resolve_path(it.get("file")))
                pl_out.append(dict(it, duration=round(d, 2)))
            self._reply(200, {{
                "file": s["file"], "loop": s["loop"], "paused": s["paused"],
                "playing": m["playing"], "fps": m["fps"],
                "position": m.get("position", 0.0), "duration": m.get("duration", 0.0),
                "speed": s["speed"], "eof": m.get("eof", False),
                "in_point": s["in_point"], "out_point": s["out_point"],
                "range_loop": s["range_loop"],
                "playlist": pl_out, "pl_index": s["pl_index"],
                "pl_auto": s["pl_auto"], "pl_loop": s["pl_loop"],
                "end_action": s["end_action"], "audio": s["audio"],
                "levels": m.get("levels", [0.0]*A_CHANNELS),
                "source": m.get("source"),
                "output": {{"width": WIDTH, "height": HEIGHT, "fps": FPS}},
                "format_warning": m.get("format_warning", ""),
                "video_max_gap_ms": m.get("video_max_gap_ms", 0.0),
                "media_root": MEDIA_ROOT, "plugin_version": PLUGIN_VERSION}})
        elif path == "/files":
            self._reply(200, {{"files": _list_files(), "media_root": MEDIA_ROOT}})
        elif path == "/lists":
            self._reply(200, {{"lists": _list_playlists(), "dir": PLAYLIST_DIR}})
        elif path == "/thumb":
            qs = self._qs()
            with state_lock: cur = state["file"]
            f = (qs.get("file") or [cur])[0]
            t = float((qs.get("t") or ["0"])[0] or 0)
            data = _thumbnail(f, t)
            if not data:
                self._reply(404, {{"error": "thumb unavailable"}}); return
            self.send_response(200); self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read()
        path = self.path.split("?", 1)[0]
        if path == "/play":
            with state_lock: state["paused"] = False
            self._reply(200, {{"ok": True}})
        elif path == "/pause":
            with state_lock: state["paused"] = True
            self._reply(200, {{"ok": True}})
        elif path == "/loop":
            with state_lock: state["loop"] = bool(body.get("loop", True))
            restart()
            self._reply(200, {{"ok": True}})
        elif path == "/seek":
            # Scrub : préserve l'état de transport. En pause, on affiche l'image à la
            # nouvelle position (mécanisme cue : 1 image écrite puis re-pause) sans
            # relancer la lecture ; en lecture, on continue de lire.
            with state_lock:
                state["seek"] = max(0.0, float(body.get("seconds") or 0.0))
                if state["paused"]:
                    state["paused"] = False   # momentané
                    state["cue"] = True       # le feeder re-pause après la 1re image
            restart()
            self._reply(200, {{"ok": True}})
        elif path == "/file":
            with state_lock:
                state["file"] = (body.get("file") or "").strip()
                state["seek"] = 0.0
                state["paused"] = False
                state["pl_index"] = -1        # charger un fichier sort du mode playlist
                state["in_point"] = None; state["out_point"] = None
            restart()
            self._reply(200, {{"ok": True, "file": state["file"]}})
        elif path == "/cue":
            with state_lock:
                state["seek"] = (state["in_point"] or 0.0)
                state["paused"] = False
                state["cue"] = True
            restart()
            self._reply(200, {{"ok": True}})
        elif path == "/speed":
            with state_lock:
                state["speed"] = _norm_speed(body.get("speed", 1.0))
                # repart à la position courante pour un changement de vitesse propre
                with metrics_lock: state["seek"] = max(0.0, float(metrics.get("position") or 0.0))
                state["paused"] = False
            restart()
            self._reply(200, {{"ok": True, "speed": state["speed"]}})
        elif path == "/step":
            n = int(body.get("frames") or 1)
            with metrics_lock: cur = float(metrics.get("position") or 0.0)
            with state_lock:
                state["seek"] = max(0.0, cur + n / float(FPS))
                state["paused"] = False
                state["cue"] = True      # écrit 1 image puis se fige
            restart()
            self._reply(200, {{"ok": True}})
        elif path == "/in":
            with metrics_lock: cur = float(metrics.get("position") or 0.0)
            with state_lock:
                v = body.get("seconds")
                state["in_point"] = max(0.0, float(v)) if v is not None else cur
                if state["out_point"] is not None and state["out_point"] <= state["in_point"]:
                    state["out_point"] = None
            self._reply(200, {{"ok": True, "in_point": state["in_point"]}})
        elif path == "/out":
            with metrics_lock: cur = float(metrics.get("position") or 0.0)
            with state_lock:
                v = body.get("seconds")
                state["out_point"] = max(0.0, float(v)) if v is not None else cur
                if state["in_point"] is not None and state["out_point"] <= state["in_point"]:
                    state["out_point"] = None
            self._reply(200, {{"ok": True, "out_point": state["out_point"]}})
        elif path == "/clearmarks":
            with state_lock:
                state["in_point"] = None; state["out_point"] = None; state["range_loop"] = False
            self._reply(200, {{"ok": True}})
        elif path == "/rangeloop":
            with state_lock: state["range_loop"] = bool(body.get("on", True))
            self._reply(200, {{"ok": True}})
        elif path == "/playlist":
            items = [_pl_item(x) for x in (body.get("files") or [])]
            items = [it for it in items if it["file"]]
            with state_lock:
                state["playlist"] = items
                if state["pl_index"] >= len(items):
                    state["pl_index"] = -1
            threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            self._reply(200, {{"ok": True, "playlist": items}})
        elif path == "/pl_add":
            item = _pl_item(body.get("file") or "")
            if not item["file"]:
                self._reply(400, {{"ok": False, "error": "fichier manquant"}}); return
            with state_lock:
                state["playlist"].append(item)
                idx = len(state["playlist"]) - 1
            threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            self._reply(200, {{"ok": True, "pl_index": idx, "file": item["file"]}})
        elif path == "/savelist":
            name, err = _save_playlist(body.get("name"))
            if err: self._reply(400, {{"ok": False, "error": err}})
            else:   self._reply(200, {{"ok": True, "name": name}})
        elif path == "/loadlist":
            items, err = _load_playlist(body.get("name"))
            if err: self._reply(400, {{"ok": False, "error": err}})
            else:   self._reply(200, {{"ok": True, "count": len(items)}})
        elif path == "/plgoto":
            # Charge un clip de la playlist. play=True => mise à l'antenne (lecture, TAKE) ;
            # play=False (défaut, double-clic) => calé sur la 1re image, en pause (cue).
            i = int(body.get("index") or 0)
            play = bool(body.get("play", False))
            with state_lock:
                pl = state["playlist"]
                if 0 <= i < len(pl):
                    it = pl[i]
                    state["pl_index"] = i; state["file"] = it["file"]
                    state["in_point"] = it.get("in"); state["out_point"] = it.get("out")
                    state["seek"] = it.get("in") or 0.0
                    state["paused"] = False
                    state["cue"] = (not play)   # cue => 1re image puis re-pause
                    ok = True
                else:
                    ok = False
            if ok: restart()
            self._reply(200 if ok else 400, {{"ok": ok, "pl_index": state["pl_index"]}})
        elif path == "/plnext" or path == "/plprev":
            # Navigation : play=True garde la lecture, sinon cale en pause sur la 1re image.
            step = 1 if path == "/plnext" else -1
            play = bool(body.get("play", False))
            with state_lock:
                pl = state["playlist"]; i = state["pl_index"]
                if pl:
                    if i < 0: i = 0
                    else: i = i + step
                    if i >= len(pl): i = 0 if state["pl_loop"] else len(pl) - 1
                    if i < 0: i = len(pl) - 1 if state["pl_loop"] else 0
                    it = pl[i]
                    state["pl_index"] = i; state["file"] = it["file"]
                    state["in_point"] = it.get("in"); state["out_point"] = it.get("out")
                    state["seek"] = it.get("in") or 0.0
                    state["paused"] = False
                    state["cue"] = (not play)
                    ok = True
                else:
                    ok = False
            if ok: restart()
            self._reply(200 if ok else 400, {{"ok": ok, "pl_index": state["pl_index"]}})
        elif path == "/plopts":
            with state_lock:
                if "auto" in body: state["pl_auto"] = bool(body.get("auto"))
                if "loop" in body: state["pl_loop"] = bool(body.get("loop"))
            self._reply(200, {{"ok": True}})
        elif path == "/endaction":
            mode = str(body.get("mode") or "freeze")
            if mode not in ("freeze", "black", "loop", "next"): mode = "freeze"
            with state_lock: state["end_action"] = mode
            self._reply(200, {{"ok": True, "end_action": mode}})
        elif path == "/audio":
            with state_lock:
                au = state["audio"]
                for key in ("mute", "solo"):
                    if key in body and isinstance(body[key], list):
                        au[key] = [bool(x) for x in (list(body[key]) + [False]*A_CHANNELS)[:A_CHANNELS]]
                if "gain" in body and isinstance(body["gain"], list):
                    au["gain"] = [max(0.0, min(4.0, float(x))) for x in
                                  (list(body["gain"]) + [1.0]*A_CHANNELS)[:A_CHANNELS]]
            self._reply(200, {{"ok": True, "audio": state["audio"]}})
        else:
            self._reply(404, {{"error": "not found"}})
    def log_message(self, *a): pass


try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
threading.Thread(target=video_feeder, daemon=True).start()
threading.Thread(target=audio_feeder, daemon=True).start()

if state["playlist"]:
    threading.Thread(target=_probe_playlist_durations, daemon=True).start()

if (state["file"] or "").strip():
    restart()

while True:
    time.sleep(1)
