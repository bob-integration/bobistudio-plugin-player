# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Player plugin (broadcast) — lit un fichier/URL/playlist et PRODUIT sur le bus MXL un flux vidéo
# (planar YUV), un flux audio (8 canaux float32, 48 kHz) et deux flux ANC (TC clip, TC antenne).
#
# Décodage par GStreamer (uridecodebin, une TÊTE par clip) ; sortie par l'élément natif bobiplayout
# (Rust, image média ≥ 0.21), cadencé par la grille TAI. Ce script pilote : transport, playlist,
# routage audio, marques, TC, API :8082 et métriques :8080. ffmpeg ne sert plus qu'à ffprobe
# (durées, TC embarqué) et aux vignettes de scrub. Cf. docs/chantiers/PLAYER_NATIF.md.
#
# Tout ce fichier est un TEMPLATE str.format() : les SEULS placeholders sont config,
# hostname, plugin_version (accolades simples). TOUTE autre accolade littérale DOIT être
# doublée, sinon str.format l'interprète comme un champ.
# ─────────────────────────────────────────────────────────────────────────────
import os, re, time, json, threading, subprocess
import bobimxl   # flowDefs, domaine, codage ANC — la sortie elle-même est écrite par l'élément natif


def _mxl_lib_state():
    """Variante libmxl réellement chargée (baseline / x86-64-v3) — diagnostic seul, ne doit
    JAMAIS faire échouer /state."""
    try:
        return bobimxl.lib_info()
    except Exception:
        return None


# Arènes malloc BORNÉES (mesuré 2026-10-11, player natif dans sa limite de 2 Go) : chaque fil de
# streaming GStreamer (démuxeur, décodeur et ses fils, une file par piste, deux têtes) prend sa
# propre arène glibc, et la mémoire libérée par l'une ne sert pas aux autres. Avant tout fil.
#
# Seuil mmap FIXE (4 Mo) : par défaut glibc le relève dynamiquement jusqu'à 32 Mo après chaque
# libération, et les grands tampons (images décodées, données compressées) finissent dans les tas,
# qui ne rendent rien au système. Mesuré 2026-10-11 en UHD 10 bits (banc mémoire, 3 cœurs) : un
# player déchargé gardait 2,6 Go ; seuil fixe → 0,8 Go, et malloc_trim après chaque retrait de
# tête (cf. _native_remove_deck) → 0,2 Go. Le pic de deux têtes passe de 1,7 à 1,35 Go d'anonyme.
_libc = None
try:
    import ctypes as _ct
    _libc = _ct.CDLL("libc.so.6")
    _libc.mallopt(-8, 2)                   # M_ARENA_MAX
    _libc.mallopt(-3, 4 << 20)             # M_MMAP_THRESHOLD (fixe : désactive l'ajustement)
    _libc.mallopt(-1, 16 << 20)            # M_TRIM_THRESHOLD
except Exception:
    pass

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)


def _decoder_threads():
    """Fils d'un décodeur libav : les cœurs RÉELLEMENT alloués au conteneur, bornés à 4. En
    automatique, chaque fil tient ses propres trames de référence — mesuré 2026-10-11 sur AVC-Intra
    1080 : 342 Mo par tête en auto contre 158 Mo à 2 fils, et le player en tient deux à la fois."""
    try:
        return max(1, min(4, len(os.sched_getaffinity(0))))
    except Exception:
        return 2


def _vconvert():
    """Conversion + mise à l'échelle sur PLUSIEURS fils : à un seul (défaut GStreamer), elles ne
    tiennent pas 20 ms par image en UHD — mesuré 2026-10-11, 2160p50 : 31 images neuves/s en
    DNxHR HQX et 22/s pour un 1080p remonté en UHD, le décodeur loin de saturer ses cœurs."""
    # Un cœur LAISSÉ à la grille de sortie : avec autant de fils que de cœurs, la conversion
    # prenait tout et la grille sautait des créneaux (46 en 12 s en UHD, mesuré 2026-10-11).
    try:
        n = max(1, min(4, len(os.sched_getaffinity(0)) - 1))
    except Exception:
        n = 2
    return "videoconvert n-threads=%d ! videoscale n-threads=%d" % (n, n)


def _cap_decoder_threads(_bin, _sub, el):
    f = el.get_factory()
    if f and f.get_name().startswith("avdec_"):
        try:
            el.set_property("max-threads", _decoder_threads())
        except Exception:
            pass

CONFIG         = {config}            # dict injected at deploy
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

# ─── Niveau de log ─────────────────────────────────────────────────────────
# `log_level` (config_schema du plugin, défaut « info ») filtre les impressions du script.
# Le critère n'est PAS « verbeux vs silencieux » mais ÉVÉNEMENT vs MÉTRIQUE :
#   debug   — le lance-flammes : par trame, par bande, décisions internes
#   info    — ÉVÉNEMENTS rares et signifiants  ← DÉFAUT (toujours visible) : démarrage/
#             arrêt, session ouverte/fermée, changement de format, reconnexion, repli sur
#             un chemin dégradé, entrée qui apparaît/disparaît, rebascule.
#   warning — anomalies et replis subis
#   error   — échecs
# RÈGLE 1 : après une panne, le journal PAR DÉFAUT doit permettre de RECONSTITUER
#   l'histoire. Élever le niveau après coup ne récupère RIEN : ce qui n'a pas été écrit
#   est perdu. On ne coupe donc pas l'information, on coupe la redondance.
# RÈGLE 2 : une MÉTRIQUE PÉRIODIQUE (fps, compteurs) ne se journalise PAS — elle est déjà
#   publiée sur :8080 et échantillonnée par l'orchestrateur. La journaliser duplique la
#   mesure ET consomme la fenêtre de rétention (journal Docker non roté : le bruit purge
#   les lignes utiles anciennes). Au mieux `debug`.
# RÈGLE 3 : un événement qui peut partir EN RAFALE s'AGRÈGE sur une fenêtre et sort en UNE
#   ligne périodique (« N frames lentes sur la dernière minute, pire … ») — le signal
#   reste, le spam disparaît.
# Réglable à chaud, sans redéployer, quand le plugin expose l'endpoint de contrôle :
# POST :8082/log_level {{"level": "debug"}} (exposé aux macros via param_tree/actions).
_LOG_ORDER = {{"debug": 10, "info": 20, "warning": 30, "error": 40}}
LOG_LEVEL = str(CONFIG.get("log_level") or "info").strip().lower()
if LOG_LEVEL not in _LOG_ORDER:
    LOG_LEVEL = "info"
_LOG_MIN = _LOG_ORDER[LOG_LEVEL]


def log(msg, niveau="info"):
    """Impression gatée par le niveau de log courant (défaut du message : « info »)."""
    if _LOG_ORDER.get(niveau, 20) >= _LOG_MIN:
        print(msg, flush=True)


def set_log_level(niveau):
    """Change le niveau à chaud. Renvoie True si le niveau est reconnu."""
    global LOG_LEVEL, _LOG_MIN
    lv = str(niveau or "").strip().lower()
    if lv not in _LOG_ORDER:
        return False
    LOG_LEVEL, _LOG_MIN = lv, _LOG_ORDER[lv]
    return True



MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"
PLAYLIST_DIR = os.path.join(MEDIA_ROOT, "Playlist")   # export/import des playlists (.json)
WIDTH      = int(CONFIG.get("width") or 1280)
HEIGHT     = int(CONFIG.get("height") or 720)

def _rate_nd(v):
    """Cadence → (num, den) EXACT. Accepte 25, 29.97, "30000/1001". Fractionnaire NTSC = N*1000/1001
    (29.97→30000/1001, 59.94→60000/1001, 23.976→24000/1001). Entier → (n, 1)."""
    try:
        if isinstance(v, str) and "/" in v:
            a, b = v.split("/"); return int(a), int(b)
        f = float(v or 25)
    except Exception:
        return 25, 1
    n = round(f)
    if abs(f - n) < 0.01:
        return (n or 25), 1
    nominal = round(f * 1001.0 / 1000.0)          # 29.97→30, 59.94→60, 23.976→24
    return nominal * 1000, 1001

FPS_NUM, FPS_DEN = _rate_nd(CONFIG.get("fps") or 25)
FPS        = max(1, round(FPS_NUM / FPS_DEN))     # entier (TC, affichage, fenêtres métriques)
# Genlock : la sortie suit TOUJOURS la grille TAI (l'élément natif y cale chaque trame). Le mode
# non genlocké est retiré depuis 0.24.0 ; une config qui le demande encore est signalée au démarrage.
_gl = CONFIG.get("genlock", True)
_GENLOCK_OFF_ASKED = not (_gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on"))

# ─── shm formats (must match the MXL pipeline exactly) ───────────────────────
CHROMA = str(CONFIG.get("chroma") or "422")
# Profondeur shm 8/10/12 bits : 8 = 1 octet/échantillon (uint8) ; 10/12 = 2 octets LE (uint16).
BIT_DEPTH = int(CONFIG.get("bit_depth") or 8)
_DEEP = BIT_DEPTH >= 10
_BPS  = 2 if _DEEP else 1
_CH = {{"420": 2, "422": 1, "444": 1}}.get(CHROMA, 1)   # diviseur hauteur chroma
# Format vidéo GStreamer correspondant au plan shm (planar YUV, LE pour 10/12 bits).
_GST_VFMT = {{
    ("420", 1): "I420", ("422", 1): "Y42B", ("444", 1): "Y444",
    ("420", 2): "I420_12LE" if BIT_DEPTH >= 12 else "I420_10LE",
    ("422", 2): "I422_12LE" if BIT_DEPTH >= 12 else "I422_10LE",
    ("444", 2): "Y444_12LE" if BIT_DEPTH >= 12 else "Y444_10LE",
}}.get((CHROMA, _BPS), "Y42B")
# Colorimétrie de SORTIE : celle que le flowDef annonce (build_flow_def, colorspace="BT709" par
# défaut, que ce lecteur ne surcharge pas). Imposée au décodage pour que l'annonce soit VRAIE : un
# décodeur qui ne déclare pas sa matrice laissait videoconvert choisir seul. Si un jour le format
# du projet porte une matrice, c'est ICI qu'elle se dérive — et elle doit aller AUSSI au flowDef.
_GST_COLORIMETRY = "bt709"

# Balayage de sortie (config `scan`, progressif par défaut). ENTRELACÉ : un grain = un CHAMP
# (modèle SDK MXL) ; l'élément éclate chaque trame tissée en deux grains-champs, jamais désentrelacée.
SCAN = str(CONFIG.get("scan") or "progressive")
INTERLACED  = SCAN.startswith("interlaced")

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8

# ── Routage audio (0.24.0) : les fichiers broadcast portent 1 à 16 PISTES (souvent mono). Chaque
# piste décodée est une source ; leurs canaux mis bout à bout forment les canaux SOURCE numérotés
# 1..N (piste 1 d'abord). Le routage dit, pour chacun des A_CHANNELS canaux de SORTIE, quel canal
# source y va — 0 = silence. Défaut : 1→1 … 8→8. Avant 0.24.0 seule la 1re piste était branchée :
# un MXF à 16 pistes mono perdait les 15 autres sans un mot.
def _parse_route(v):
    if isinstance(v, str):
        v = [x for x in v.replace(";", ",").split(",")]
    out = []
    for i in range(A_CHANNELS):
        try:
            n = int(v[i]) if (v is not None and i < len(v)) else i + 1
        except (TypeError, ValueError):
            n = i + 1
        out.append(max(0, n))
    return out

VIDEO_SHM = HOSTNAME
AUDIO_SHM = HOSTNAME + "_audio"
# Sortie MONITORING : flux audio à part, 2 canaux (gauche, droite), même horloge que l'antenne.
# Chaque côté reçoit un canal SOURCE du clip, choisi dans la matrice de routage ; ni gain, ni
# mute, ni solo — c'est une écoute, elle ne change rien à ce qui part à l'antenne. Le monitoring
# WebRTC écoute ce flux (port `monitor: true` du manifeste).
MONITOR_SHM = HOSTNAME + "_monitor"

# ─── ANC : deux flux 2110-40 (RFC 8331), écrits par l'élément au même index que la trame ────
ANC0_SHM  = HOSTNAME + "_anc_1"     # TC clip (embarqué du clip, sinon free-run 0)
ANC1_SHM  = HOSTNAME + "_anc_2"     # TC Antenne (playlist : ascendant / décompte)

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

# ── MODE TRANCHE : slice_mode=true → le flowDef vidéo annonce `slice_height` (même algo que
# delay/pyramide), et l'aval slice-aware lit par bandes. La trame étant déjà COMPLÈTE (décodée),
# l'élément valide toutes ses tranches d'un coup. Inéligible : entrelacé, ou hauteur sans diviseur.
SLICE_MODE  = _as_bool(CONFIG.get("slice_mode"), default=False)
SLICE_LINES = max(1, int(CONFIG.get("slice_lines") or 36))
_SLICE_TARGET = max(1, 1080 // SLICE_LINES)

def _out_slice_h(oh, ch=1):
    """slice_height de la sortie : le plus petit diviseur sh de oh avec sh ≥ max(1, oh // _SLICE_TARGET),
    MULTIPLE de ch (lignes chroma entières par bande). Aucun diviseur raisonnable → 0 = inéligible."""
    lo = max(1, oh // _SLICE_TARGET)
    for sh in range(lo, oh // 2 + 1):
        if oh % sh == 0 and sh % ch == 0:
            return sh
    return 0

V_SLICE_H = _out_slice_h(HEIGHT, _CH) if (SLICE_MODE and not INTERLACED) else 0
_SLICE_KW = {{"slice_height": V_SLICE_H}} if V_SLICE_H else {{}}
if SLICE_MODE:
    log("slice_mode %s : sortie %s %s" % ("actif" if V_SLICE_H else "INÉLIGIBLE", HOSTNAME,
        ("tranchée par %d lignes (%d tranches)" % (V_SLICE_H, HEIGHT // V_SLICE_H)) if V_SLICE_H
        else "(%s) → image entière"
        % ("entrelacé" if INTERLACED else "hauteur %d sans diviseur" % HEIGHT)), "info")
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
    "loop":       _as_bool(CONFIG.get("loop"), default=True),    # clip loop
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
                    "gain": [1.0]*A_CHANNELS,
                    "route": _parse_route(CONFIG.get("audio_route")),
                    "monitor": [1, 2]}},
    # TC Antenne (niveau playlist) : mode 'up' (ascendant) | 'down' (décompte) ; cible du décompte
    # 'playlist_end' (fin de playlist) | 'next_pause' (prochain item marqué pause).
    # ── SOUS-TITRES OP-47, DANS LE FLUX ANC DU TC CLIP ──────────────────────────────────
    # ⚠ POURQUOI CE GÉNÉRATEUR EXISTE : il n'y avait AUCUNE source de sous-titres sur le parc.
    # La seule source 2110 externe émet un 2110-40 bien formé mais VIDE, et le seul producteur
    # ANC interne — ce lecteur — n'écrivait que du timecode. Un décodeur OP-47 mis en service
    # sans source réelle ne peut être prouvé que par un aller-retour sur lui-même, ce qui ne
    # démontre que sa cohérence interne. Ceci donne une vraie source sur le bus.
    #
    # ⚠ ET CE QU'ELLE PROUVE A UNE LIMITE, qu'il faut écrire plutôt que laisser croire :
    # `op47_encode_lignes` fabrique une charge MINIMALE — ni descripteurs de ligne, ni compteur
    # de séquence, ni checksum de paquet — parce que la structure exacte de l'en-tête OP-47
    # n'a pas pu être vérifiée sur la norme. C'est une mire de CHAÎNE INTERNE (écriture → bus →
    # décodage), pas une mire de conformité opposable à un tiers. Ne pas la vendre comme telle.
    "soustitre": {{"actif": bool((CONFIG.get("soustitre") or {{}}).get("actif")),
                   "lignes": list((CONFIG.get("soustitre") or {{}}).get("lignes") or
                                  ["BOBI STUDIO - MIRE OP-47"]),
                   "magazine": int((CONFIG.get("soustitre") or {{}}).get("magazine") or 8),
                   "page": int((CONFIG.get("soustitre") or {{}}).get("page") or 801)}},
    "antenna_tc": {{"mode": str((CONFIG.get("antenna_tc") or {{}}).get("mode") or "up"),
                    "target": str((CONFIG.get("antenna_tc") or {{}}).get("target") or "playlist_end")}},
    "_clip_tc":   0,          # TC de départ du clip courant (en frames @FPS), 0 si non embarqué
    "_ant_frames": 0,         # compteur antenne ascendant (frames jouées depuis reset playlist)
    "_base":      0.0,        # seek value used at last (re)spawn (position origin)
    "_eof_gen":   -1,         # last generation for which EOF was already handled
}}
# gen suit state["gen"] une fois la tête en place ; atracks = canaux par piste du clip à l'antenne
# (recopiés depuis l'élément), dans l'ordre du fichier — [{{sink, ch}}].
engine = {{"atracks": [], "gen": -1}}
metrics_lock = threading.Lock()
metrics = {{"fps": 0.0, "frame_index": 0, "playing": False,
            "video_max_gap_ms": 0.0, "source": None, "format_warning": "",
            "duration": 0.0, "position": 0.0, "eof": False,
            "levels": [0.0]*A_CHANNELS,
            "slice_mode": bool(V_SLICE_H),
            "plugin_version": PLUGIN_VERSION}}

# durée probée, mémorisée par chemin résolu (évite de reprober à chaque restart).
_dur_cache = {{}}
_dur_lock = threading.Lock()

# ─── Instrumentation : journal moteur (erreurs bus GStreamer, diagnostic) ────
# Clé metrics conservée 'ffmpeg_log' pour compat UI ; contenu = messages moteur.
ffmpeg_log = []
ffmpeg_log_lock = threading.Lock()
def _log_engine(msg):
    with ffmpeg_log_lock:
        ffmpeg_log.append(str(msg))
        del ffmpeg_log[:-20]



# `.mxf` manquait jusqu'en 0.24.1 : LE conteneur broadcast (AVC-Intra, XAVC, DNxHD, IMX…) était
# lisible par chemin mais n'apparaissait jamais dans le navigateur de fichiers du lecteur.
MEDIA_EXTS = (".mxf", ".mov", ".mp4", ".mkv", ".avi", ".ts", ".mts", ".m2ts", ".m4v", ".webm",
              ".mpg", ".mpeg", ".m2v", ".gxf", ".dv",
              ".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg")

def _list_files():
    """Liste les fichiers média sous MEDIA_ROOT (récursif), chemins relatifs + taille.
    `recording` : fichier en cours d'enregistrement, lisible en différé (cf. _growing_info)."""
    out = []
    try:
        for root, _dirs, files in os.walk(MEDIA_ROOT):
            _dirs[:] = [d for d in _dirs if not d.startswith(".")]     # .thumbs, .player…
            names = set(files)
            for fn in sorted(files):
                if fn.lower().endswith(MEDIA_EXTS):
                    full = os.path.join(root, fn)
                    try: size = os.path.getsize(full)
                    except Exception: size = 0
                    m = re.match(r"(.*)_a\d+\.mxf$", fn)
                    if m and m.group(1) + "_v1.mxf.xml" in names:
                        continue            # piste audio d'un clip Avid : se charge avec son _v1
                    try: mtime = int(os.path.getmtime(full))
                    except Exception: mtime = 0
                    e = {{"path": os.path.relpath(full, MEDIA_ROOT), "size": size, "mtime": mtime}}
                    inf = _info_cached(full)
                    if inf is not None:
                        e["info"] = inf
                    tv = _poster_version(full)
                    if tv:
                        e["thumb"] = tv
                    if fn.endswith("_v1.mxf") and fn + ".xml" in names:
                        e["avid"] = True
                        g = _growing_info(full)
                        if g and g["recording"]:
                            e["recording"] = True
                            e["duration"] = g["duration"]
                    out.append(e)
    except Exception:
        pass
    return out


# ─── BIBLIOTHÈQUE : fiche technique des médias + récents ─────────────────────────────────────
# La console choisit un média dans une bibliothèque (nom, durée, format, pistes audio) au lieu d'une
# liste déroulante de noms. La fiche vient de ffprobe, une fois par fichier : elle est gardée en
# mémoire tant que la taille et la date du fichier ne bougent pas (un fichier en cours d'écriture
# change à chaque appel et n'est donc jamais figé). Le probe est fait à la DEMANDE de la console,
# par lots bornés (cf. /media_info) : sonder d'un coup un volume de plusieurs centaines de fichiers
# bloquerait l'API plusieurs minutes.
_info_lock = threading.Lock()
_info_cache = {{}}              # chemin absolu -> (size, mtime, fiche)
RECENT_MAX = 20
RECENT_FILE = os.path.join(MEDIA_ROOT, ".player", "%s-recent.json" % HOSTNAME)


def _media_info(full):
    """Fiche technique d'un fichier : durée, vidéo (w, h, fps, balayage, codec), audio (une entrée
    par piste : canaux, codec). None si illisible."""
    try:
        st = os.stat(full)
    except OSError:
        return None
    key = (st.st_size, int(st.st_mtime))
    with _info_lock:
        c = _info_cache.get(full)
        if c and c[:2] == key:
            return c[2]
    g = _avid_sidecar(full)
    if g is not None:
        w, h = g["size"] or (0, 0)
        rn, rd = g["rate"] or (0, 1)
        d = os.path.dirname(full); pre = os.path.basename(full)[:-len("_v1.mxf")]
        try:
            na = len([f for f in os.listdir(d) if re.match(re.escape(pre) + r"_a\d+\.mxf$", f)])
        except OSError:
            na = 0
        info = {{"duration": g["duration"], "width": w, "height": h, "fps": round(rn / float(rd or 1), 3),
                 "scan": "", "vcodec": "Avid", "audio": [{{"channels": 1, "codec": "pcm"}}] * na}}
    else:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name,width,height,r_frame_rate,field_order,channels:format=duration",
                 "-of", "json", full],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
            j = json.loads(out.stdout.decode("utf-8", "replace") or "{{}}")
        except Exception:
            return None
        info = {{"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "scan": "", "vcodec": "", "audio": []}}
        try:
            info["duration"] = float((j.get("format") or {{}}).get("duration") or 0.0)
        except (TypeError, ValueError):
            pass
        for x in j.get("streams") or []:
            if x.get("codec_type") == "video" and not info["vcodec"]:
                num, _, den = (x.get("r_frame_rate") or "0/1").partition("/")
                try:
                    fps = float(num) / float(den) if float(den or 0) else 0.0
                except ValueError:
                    fps = 0.0
                fo = x.get("field_order") or ""
                info.update(width=int(x.get("width") or 0), height=int(x.get("height") or 0),
                            fps=round(fps, 3), vcodec=x.get("codec_name") or "",
                            scan="i" if fo in ("tt", "bb", "tb", "bt") else ("p" if fo == "progressive" else ""))
            elif x.get("codec_type") == "audio":
                info["audio"].append({{"channels": int(x.get("channels") or 0), "codec": x.get("codec_name") or ""}})
    g2 = _growing_info(full)
    if not (g2 and g2.get("recording")):
        with _info_lock:
            _info_cache[full] = (key[0], key[1], info)
    return info


def _info_cached(full):
    """Fiche déjà connue (et toujours valide) d'un fichier, sans sonder. None sinon."""
    with _info_lock:
        c = _info_cache.get(full)
    if not c:
        return None
    try:
        st = os.stat(full)
    except OSError:
        return None
    return c[2] if c[:2] == (st.st_size, int(st.st_mtime)) else None


def _recent_load():
    try:
        with open(RECENT_FILE, "r", encoding="utf-8") as f:
            r = json.load(f)
        return [str(x) for x in r if isinstance(x, str)][:RECENT_MAX]
    except (OSError, ValueError):
        return []


_recent = _recent_load()


def _recent_add(f):
    """Média chargé → tête des récents (persistés sur le volume média : ils survivent au
    redéploiement du player, pas seulement à un rechargement de la page)."""
    f = (f or "").strip()
    if not f:
        return
    with state_lock:
        if f in _recent:
            _recent.remove(f)
        _recent.insert(0, f)
        del _recent[RECENT_MAX:]
        snap = list(_recent)
    try:
        os.makedirs(os.path.dirname(RECENT_FILE), exist_ok=True)
        with open(RECENT_FILE + ".tmp", "w", encoding="utf-8") as fo:
            json.dump(snap, fo)
        os.replace(RECENT_FILE + ".tmp", RECENT_FILE)
    except OSError as e:
        log("récents non enregistrés : %s" % e, "warning")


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
            state["_ant_frames"] = 0; _native_antenna_reset()
        threading.Thread(target=_probe_playlist_durations, daemon=True).start()
        return items, None
    except Exception as e:
        return None, str(e)


# ─── SERVEUR RÉSEAU : partages montés sous /mnt/ext (service storage) ───────────────────────────
# Décision du 2026-10-10 : on NAVIGUE dans un partage, on n'y LIT jamais. Charger un fichier
# réseau = le COPIER d'abord sur le volume média du nœud (« Copies réseau/<partage>/<chemin> »),
# puis lire la copie — une lecture directe sur SMB tiendrait la cadence d'antenne à la merci du
# réseau et du serveur. Une copie déjà faite et identique (taille, date) est réutilisée. Une seule
# copie à la fois ; sa progression est publiée dans /state (`ext_copy`). Chemin réseau côté API :
# « ext:<partage>/<chemin> ».
EXT_ROOT = "/mnt/ext"
EXT_PREFIX = "ext:"
EXT_COPY_DIR = os.path.join(MEDIA_ROOT, "Copies réseau")
_EXT_MARGIN = 2 << 30                  # espace laissé libre sur le volume média après une copie
_ext_lock = threading.Lock()
_ext = {{"state": "", "src": "", "dst": "", "done": 0, "total": 0, "error": "", "t0": 0.0}}


def _ext_abs(rel):
    """Chemin absolu sous EXT_ROOT, ou None s'il en sort (`..`, lien…)."""
    rel = (rel or "").strip().lstrip("/")
    full = os.path.realpath(os.path.join(EXT_ROOT, rel))
    root = os.path.realpath(EXT_ROOT)
    return full if (full == root or full.startswith(root + os.sep)) else None


def _ext_browse(rel):
    """Un niveau d'un partage : dossiers et fichiers médias (pas de parcours récursif — un
    partage compte des milliers de fichiers, et chaque niveau traverse le réseau)."""
    full = _ext_abs(rel)
    if full is None or not os.path.isdir(full):
        return None
    dirs, files = [], []
    try:
        for e in sorted(os.scandir(full), key=lambda x: x.name.lower()):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    dirs.append(e.name)
                elif e.name.lower().endswith(MEDIA_EXTS):
                    files.append({{"name": e.name, "size": e.stat().st_size}})
            except OSError:
                continue
    except OSError as ex:
        return {{"error": str(ex), "dirs": [], "files": []}}
    return {{"dirs": dirs, "files": files}}


def _ext_fetch(rel, on_done):
    """Copie locale du fichier réseau `rel`, puis on_done(<chemin relatif à MEDIA_ROOT>). Renvoie
    (True, "") si la copie démarre (ou est déjà faite), (False, raison) sinon."""
    src = _ext_abs(rel)
    if src is None or not os.path.isfile(src):
        return False, "fichier réseau introuvable : %s" % rel
    rel_clean = os.path.relpath(src, os.path.realpath(EXT_ROOT))
    dst = os.path.join(EXT_COPY_DIR, rel_clean)
    local_rel = os.path.relpath(dst, MEDIA_ROOT)
    try:
        st = os.stat(src)
    except OSError as e:
        return False, "lecture impossible : %s" % e
    try:
        d = os.stat(dst)
        if d.st_size == st.st_size and d.st_mtime >= st.st_mtime - 1:
            log("copie réseau déjà présente : %s" % local_rel, "info")
            on_done(local_rel)
            return True, ""
    except OSError:
        pass
    with _ext_lock:
        if _ext["state"] == "copie":
            if _ext["src"] == rel_clean:
                return True, ""                      # déjà en cours : rien à relancer
            return False, "une copie réseau est déjà en cours (%s)" % _ext["src"]
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            vfs = os.statvfs(os.path.dirname(dst))
            free = vfs.f_bavail * vfs.f_frsize
        except OSError as e:
            return False, "volume média inaccessible : %s" % e
        if free < st.st_size + _EXT_MARGIN:
            return False, "place insuffisante sur le volume média : %.1f Go libres pour %.1f Go à copier" % (
                free / 1e9, st.st_size / 1e9)
        _ext.update(state="copie", src=rel_clean, dst=local_rel, done=0, total=st.st_size, error="", t0=time.time())

    def _run():
        part = dst + ".part"
        try:
            with open(src, "rb") as fi, open(part, "wb") as fo:
                while True:
                    b = fi.read(8 << 20)
                    if not b:
                        break
                    fo.write(b)
                    with _ext_lock:
                        _ext["done"] += len(b)
            os.utime(part, (st.st_atime, st.st_mtime))
            os.replace(part, dst)
            dt = time.time() - _ext["t0"]
            log("copie réseau faite : %s (%.1f Go en %.0f s, %.0f Mo/s)" % (
                local_rel, st.st_size / 1e9, dt, st.st_size / 1e6 / max(dt, 0.001)), "info")
            with _ext_lock:
                _ext["state"] = "faite"
            on_done(local_rel)
        except Exception as e:                       # noqa: BLE001
            log("copie réseau ÉCHOUÉE : %s — %s" % (rel_clean, e), "error")
            with _ext_lock:
                _ext.update(state="erreur", error=str(e))
            try:
                os.remove(part)
            except OSError:
                pass
    threading.Thread(target=_run, daemon=True, name="copie-reseau").start()
    return True, ""


def _resolve_path(f):
    """A local path under MEDIA_ROOT, an absolute path, or an http(s):// URL."""
    f = (f or "").strip()
    if not f:
        return ""
    if f.startswith("http://") or f.startswith("https://") or f.startswith("/"):
        return f
    return os.path.join(MEDIA_ROOT, f)

# ─── LECTURE EN DIFFÉRÉ D'UN FICHIER EN COURS D'ENREGISTREMENT (« chase play ») ──────────────
# Le recorder (≥ 0.20) écrit, à côté d'un fichier lisible en cours d'écriture (MOV fragmenté ou
# MXF), un sidecar <fichier>.xml dont <status> vaut « recording » et <duration> la durée atteinte,
# réécrit chaque seconde ; « closed » une fois le fichier finalisé. Un tel fichier se lit par
# l'élément bobigrowsrc (image média ≥ 0.22, URI bobigrow://) : une lecture qui dépasse la fin
# ATTEND la suite au lieu de finir, et les démuxeurs gardent leurs seeks. Quand le sidecar passe à
# « closed », la source est prévenue (`growing` = faux) et la fin du fichier devient une vraie fin
# de clip. Filet si le recorder meurt sans clore : 15 s sans octet neuf (`idle-timeout`).
_GROWSRC = Gst.ElementFactory.find("bobigrowsrc") is not None
_GROW_SCHEME = "bobigrow://"


def _growing_info(path):
    """{{recording, duration}} d'après le sidecar du recorder, ou None (pas de sidecar lisible)."""
    try:
        with open(path + ".xml", "r", encoding="utf-8") as f:
            x = f.read(4096)
    except OSError:
        return None
    import re
    st = re.search(r"<status>\s*(\w+)\s*</status>", x)
    du = re.search(r"<duration>\s*([0-9.]+)\s*</duration>", x)
    gr = re.search(r"<growing>\s*(\w*)\s*</growing>", x)
    ra = re.search(r'rate="(\d+)/(\d+)"', x) or re.search(r'fps="(\d+)"()', x)
    tc = re.search(r'<timecode[^>]*start="([0-9:;]+)"', x)
    wh = re.search(r'<format width="(\d+)" height="(\d+)"', x)
    return {{"recording": bool(st and st.group(1) == "recording"),
            "duration": float(du.group(1)) if du else 0.0,
            "growing": gr.group(1) if gr else "",
            "rate": (int(ra.group(1)), int(ra.group(2) or 1)) if ra else None,
            "tc": tc.group(1) if tc else "",
            "size": (int(wh.group(1)), int(wh.group(2))) if wh else None}}


# ─── CLIPS AVID OP-ATOM (recorder ≥ 0.22, `growing=avid`) ──────────────────────────────────────
# Un clip = <clip>_v1.mxf (DNxHD) + <clip>_aN.mxf (un canal PCM 24 bits chacun). Pendant l'écriture,
# bmx laisse NULLE la longueur de la KLV d'essence (Media Composer déduit la durée de la taille du
# fichier) : ni mxfdemux ni ffmpeg n'y trouvent rien. La tête lit donc l'essence elle-même —
# bobigrowsrc en mode UNITÉS (image média ≥ 0.24) : image par image (taille fixe du DNxHD, CID
# constant) et audio par blocs de 20 ms — puis avdec_dnxhd. Sert aussi au clip CLOS : uridecodebin
# n'y voyait que l'image (l'audio est dans d'autres fichiers). Mesuré le 2026-10-11 : clip en cours
# relu en entier (700/700 trames), seek, fin exacte au clos, 1080p50 et 1080i25.
_AVID_SCHEME = "bobiavid://"
_VC3_HEAD = bytes.fromhex("0000028001")
_AVID_AUNIT = 960                     # échantillons par tampon audio (20 ms à 48 kHz)


def _growsrc_has_units():
    try:
        e = Gst.ElementFactory.make("bobigrowsrc", None)
        return e is not None and e.find_property("frame-size") is not None
    except Exception:
        return False


_GROWSRC_UNITS = _growsrc_has_units()


def _klv_essence(path, limit=4 << 20):
    """(début des données, position du champ longueur de 8 octets) de la 1re KLV d'essence."""
    with open(path, "rb") as f:
        d = f.read(limit)
    off = 0
    while off + 17 <= len(d):
        k = d[off:off + 16]
        b = d[off + 16]
        if b < 0x80:
            ln, hl, lo = b, 17, 0
        else:
            nb = b & 0x7F
            if off + 17 + nb > len(d):
                return None
            ln, hl = int.from_bytes(d[off + 17:off + 17 + nb], "big"), 17 + nb
            lo = off + 17 if nb == 8 else 0
        if k[:4] == b"\x06\x0e\x2b\x34" and (k[4:11].hex() == "010201010d0103" or k[8:12].hex() == "0e040301"):
            return off + hl, lo
        off += hl + ln
    return None


def _avid_layout(v1):
    """Disposition d'un clip Avid, ou None tant que deux images ne sont pas écrites."""
    pre = v1[:-len("_v1.mxf")]
    d, base = os.path.dirname(pre), os.path.basename(pre)
    ess = _klv_essence(v1)
    if not ess:
        return None
    voff, vlo = ess
    with open(v1, "rb") as f:
        f.seek(voff)
        h = f.read(4 << 20)
    if h[:5] != _VC3_HEAD:
        return None
    il = bool(h[5] & 2)
    i = 1
    while True:                       # une unité = l'image ENTIÈRE (les deux champs en entrelacé)
        i = h.find(_VC3_HEAD, i)
        if i < 0:
            return None
        if not il or (h[i + 5] & 1) == (h[5] & 1):
            break
        i += 1
    g = _growing_info(v1) or {{}}
    audio = []
    for fn in sorted((x for x in os.listdir(d) if re.match(re.escape(base) + r"_a\d+\.mxf$", x)),
                     key=lambda x: int(x[len(base) + 2:-4])):
        e = _klv_essence(os.path.join(d, fn))
        if e:
            audio.append((os.path.join(d, fn), e[0], e[1]))
    return {{"voff": voff, "vlo": vlo, "fsize": i, "width": int.from_bytes(h[0x1a:0x1c], "big"),
            "height": int.from_bytes(h[0x18:0x1a], "big") * (2 if il else 1), "interlaced": il,
            "rate": g.get("rate") or (FPS_NUM, FPS_DEN), "audio": audio, "recording": bool(g.get("recording"))}}


def _avid_unit_src(path, off, lo, fsize, rn, rd, caps, growing, start_s=0.0, stop_s=None):
    s = Gst.ElementFactory.make("bobigrowsrc", None)
    s.set_property("start-time", int(max(0.0, start_s) * Gst.SECOND))
    if stop_s:
        s.set_property("stop-time", int(stop_s * Gst.SECOND))
    s.set_property("location", path)
    s.set_property("data-offset", off)
    s.set_property("length-offset", lo)
    s.set_property("rate-n", rn)
    s.set_property("rate-d", rd)
    s.set_property("caps", Gst.Caps.from_string(caps))
    s.set_property("growing", growing)
    s.set_property("frame-size", fsize)      # en DERNIER : bascule la source en format temps
    return s


def _avid_head(name, v1, start_s=0.0, stop_s=None):
    """Bin « dec_<tête> » : image DNxHD décodée + un pad audio par fichier _aN. (bin, sources) ou
    (None, []) si le clip n'a pas encore deux images écrites au bout de 8 s."""
    lay = None
    t_end = time.time() + 8.0
    while time.time() < t_end:
        try:
            lay = _avid_layout(v1)
        except OSError:
            lay = None
        if lay:
            break
        time.sleep(0.2)
    if not lay:
        return None, []
    rn, rd = lay["rate"]
    b = Gst.Bin.new("dec_" + name)
    vs = _avid_unit_src(v1, lay["voff"], lay["vlo"], lay["fsize"], rn, rd,
                        "video/x-dnxhd,width=%d,height=%d,framerate=%d/%d" % (lay["width"], lay["height"], rn, rd),
                        lay["recording"], start_s, stop_s)
    dec = Gst.ElementFactory.make("avdec_dnxhd", None)
    _cap_decoder_threads(None, None, dec)
    b.add(vs)
    b.add(dec)
    vs.link(dec)
    b.add_pad(Gst.GhostPad.new("video", dec.get_static_pad("src")))
    srcs = [vs]
    for k, (path, off, lo) in enumerate(lay["audio"]):
        a = _avid_unit_src(path, off, lo, _AVID_AUNIT * 3, A_SAMPLE_RATE, _AVID_AUNIT,
                           "audio/x-raw,format=S24LE,layout=interleaved,rate=%d,channels=1" % A_SAMPLE_RATE,
                           lay["recording"], start_s, stop_s)
        b.add(a)
        b.add_pad(Gst.GhostPad.new("audio_%d" % k, a.get_static_pad("src")))
        srcs.append(a)
    log("clip Avid %s : DNxHD %dx%d%s, unité %d o, %d piste(s) audio%s" % (
        os.path.basename(v1), lay["width"], lay["height"], "i" if lay["interlaced"] else "p", lay["fsize"],
        len(lay["audio"]), " — en cours d'enregistrement" if lay["recording"] else ""), "info")
    return b, srcs


def _to_uri(path):
    """Chemin local OU URL → URI GStreamer (file://… pour un chemin local ; bobigrow://… pour un
    fichier en cours d'enregistrement, cf. ci-dessus)."""
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://") or path.startswith("file://"):
        return path
    uri = Gst.filename_to_uri(path)
    g = _growing_info(path)
    if g and g["growing"] == "avid" and path.endswith("_v1.mxf"):
        if _GROWSRC_UNITS:
            return _AVID_SCHEME + uri[len("file://"):]
        if g["recording"]:
            log("%s : enregistrement Avid en cours — il faut bobi-media ≥ 0.24 pour le suivre ; lisible "
                "une fois clos (image seule)" % os.path.basename(path), "warning")
        return uri
    if g and g["recording"]:
        if _GROWSRC:
            return _GROW_SCHEME + uri[len("file://"):]
        log("%s est en cours d'enregistrement mais l'image n'a pas l'élément bobigrowsrc (bobi-media "
            "≥ 0.22) : lecture limitée à ce qui est déjà écrit" % os.path.basename(path), "warning")
    return uri



# ─── timecode / sous-titres ─────────────────────────────────────────────────

def _tc_str_to_frames(tc):
    """'HH:MM:SS:FF' ou 'HH:MM:SS;FF' → frames @FPS. 0 si vide/invalide."""
    import re
    m = re.match(r"\s*(\d+):(\d+):(\d+)[:;](\d+)", tc or "")
    if not m:
        return 0
    h, mi, s, f = (int(x) for x in m.groups())
    return (h * 3600 + mi * 60 + s) * FPS + f

def _op47_paquet():
    """Paquet OP-47 (DID 0x43 SDID 0x02) portant les lignes de sous-titre, ou None.

    ⚠ MINIMAL, ET C'EST DIT. Voir le commentaire de l'état `soustitre` : cette charge prouve la
    chaîne interne, pas la conformité à un tiers."""
    with state_lock:
        st = dict(state.get("soustitre") or {{}})
    if not st.get("actif"):
        return None
    lignes = [str(x) for x in (st.get("lignes") or []) if str(x).strip()][:4]
    if not lignes:
        return None
    try:
        udw = bobimxl.op47_encode_lignes(lignes, magazine=int(st.get("magazine") or 8))
    except Exception:                                              # noqa: BLE001
        return None
    # Ligne 20 : la première ligne VBI de la zone télétexte en 625, celle qu'un décodeur
    # cherche par défaut. Le descripteur n'étant pas posé, c'est l'adresse ANC qui la porte.
    return {{"did": 0x43, "sdid": 0x02, "line": 20, "hori": 0xFFF, "udw": udw}}



def _avid_sidecar(path):
    """Sidecar d'un clip Avid du recorder, ou None. Ces clips ne passent PAS par ffprobe : sur un
    clip en cours (longueur d'essence nulle), il lisait le fichier jusqu'à son délai de 8 s, deux
    fois par chargement — l'API du player restait bloquée ~16 s (mesuré le 2026-10-11)."""
    if not path or not path.endswith("_v1.mxf"):
        return None
    g = _growing_info(path)
    return g if g and g["growing"] == "avid" else None


def _probe_tc(path):
    """TC embarqué de départ du média (tag 'timecode' piste ou conteneur) → frames @FPS. 0 sinon."""
    if not path:
        return 0
    g = _avid_sidecar(path)
    if g is not None:
        return _tc_str_to_frames(g["tc"])
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "default=nw=1:nk=1",
             "-show_entries", "stream_tags=timecode:format_tags=timecode", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        lines = [l.strip() for l in out.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
        return _tc_str_to_frames(lines[0]) if lines else 0
    except Exception:
        return 0


# ─── probe source format + duration (diagnostic CPU scaling, timeline) ────────
def _probe(path):
    """ffprobe : 1re piste vidéo (w/h/fps) + durée du conteneur. Best-effort, timeout court."""
    if not path:
        return None
    g = _avid_sidecar(path)
    if g is not None:
        w, h = g["size"] or (0, 0)
        rn, rd = g["rate"] or (0, 1)
        return {{"width": w, "height": h, "fps": round(rn / float(rd or 1), 3), "duration": g["duration"]}}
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
    g = _growing_info(path) if not path.startswith(("http://", "https://")) else None
    if g and g["recording"]:
        return g["duration"]
    info = _probe(path)
    d = float((info or {{}}).get("duration") or 0.0)
    with _dur_lock:
        _dur_cache[path] = d
    return d

def _dur_cached(path):
    """Durée déjà mémorisée pour ce chemin, sans prober (0.0 si inconnue). Pour /state
    (jamais bloquant). Le probe réel est fait en tâche de fond par _probe_playlist_durations.
    Un fichier en cours d'enregistrement n'est jamais mémorisé : sa durée croît (cf. _native_sync)."""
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
    g = _growing_info(path) if path and not path.startswith(("http://", "https://")) else None
    if src:
        dur = float(src.get("duration") or 0.0)
        if g and g["recording"]:
            dur = g["duration"]              # pas mémorisée : elle croît
        else:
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
        metrics["recording_source"] = bool(g and g["recording"])



# ─── transport ────────────────────────────────────────────────────────────────
def restart():
    """(Re)charge depuis l'état courant : nouvelle tête, mise à l'antenne (cf. _native_restart)."""
    return _native_restart()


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
            action = "rewind"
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
            action = "rewind"
        elif state["loop"] and idx < 0 and state["out_point"] is None:
            # clip seul en lecture bouclée : on relit depuis le point In (ou 0).
            state["seek"] = state["in_point"] or 0.0
            state["paused"] = False
            action = "rewind"
        else:
            action = state["end_action"]
        if action == "loop":
            state["seek"] = (state["in_point"] or 0.0)
            state["paused"] = False
            action = "rewind"
    with metrics_lock:
        metrics["eof"] = True
        metrics["playing"] = False
        metrics["fps"] = 0.0
    if action in ("rewind", "restart"):
        # Ici seulement quand AUCUNE tête n'était armée (sinon l'élément a déjà basculé, sans
        # trame tenue) : on recharge, et l'élément tient la dernière image jusqu'à la 1re neuve.
        restart()
    # freeze : ne rien faire (le feeder tient la dernière image, paused implicite)
    # black  : le feeder écrit une image noire (flag lu via metrics["eof"] + end_action)


# ─── MOTEUR (élément GStreamer bobiplayout, cf. docs/chantiers/PLAYER_NATIF.md) ──────────────
# Le chemin temps réel n'est pas en Python : un pipeline PERMANENT porte l'élément bobiplayout
# (Rust, image média ≥ 0.21), qui sort vidéo / audio / ANC sur la grille TAI. Ici on le PILOTE :
# - chaque chargement = une TÊTE de lecture (uridecodebin + conversions) branchée sur ses pads
#   video_<tête> / audio_<tête>_<n>, mise à l'antenne puis retirée quand une autre la remplace ;
# - la boucle et l'enchaînement de playlist sont PRÉPARÉS : la tête suivante est armée
#   (`next-deck`) pendant que l'active joue, et l'élément bascule à la trame près ; l'état du
#   player suit la bascule (_native_on_switch) ;
# - un fil de synchronisation recopie l'état du player vers l'élément (pause, cue, vitesse,
#   audio, TC antenne, OP-47) et ses compteurs vers les métriques.
# Le moteur Python historique est RETIRÉ en 0.27.0 : il tenait ~1 s d'image à chaque changement
# de clip et n'apportait aucune fonction que l'élément n'ait pas. Sans l'élément, le player ne
# démarre PAS (et le dit) plutôt que de retomber en silence sur un chemin dégradé.
if Gst.ElementFactory.find("bobiplayout") is None:
    log("ERREUR : l'élément GStreamer bobiplayout est absent de l'image — il faut bobi-media ≥ 0.21 "
        "sur ce nœud (Réglages → Flotte → pousser les images). Le player ne démarre pas.", "error")
    raise SystemExit(1)
if str(CONFIG.get("engine") or "native").strip().lower() != "native":
    log("config engine=%s ignorée : le moteur Python est retiré depuis 0.27.0" % CONFIG.get("engine"), "warning")

_nat = {{"pipe": None, "po": None, "decks": {{}}, "active": "", "armed": None, "seq": 0, "restarting": 0,
        "eos_deck": None, "eos_wait": None, "sig": None, "lock": threading.Lock(), "retiring": set(),
        "removing": 0}}
# Sortie 8 bits : la chaîne accepte AUSSI le 10/12 bits de même chroma, que l'élément réduit
# lui-même pendant sa copie dans le grain (image média ≥ 0.25). Une source 10 bits traverse alors
# videoconvert en transparence — il coûtait 1,3 cœur par tête en UHD 4:2:2 pour cette seule
# réduction (mesuré le 2026-10-11). Les autres sources sont converties vers le 8 bits, cité en
# premier. Sans l'élément qui sait réduire (image plus ancienne), on garde le seul format de sortie.
def _vfmt_list():
    if _BPS != 1 or not _PLAYOUT_NARROWS:
        return _GST_VFMT
    deep = {{"420": ("I420_10LE", "I420_12LE"), "422": ("I422_10LE", "I422_12LE"),
             "444": ("Y444_10LE", "Y444_12LE")}}.get(CHROMA)
    return "{{ %s }}" % ", ".join((_GST_VFMT,) + deep) if deep else _GST_VFMT


def _playout_narrows():
    """L'élément bobiplayout réduit-il le 10/12 bits lui-même ? (version du plugin ≥ 0.2.0)"""
    try:
        p = Gst.Registry.get().find_plugin("bobimxl")
        v = tuple(int(x) for x in (p.get_version() if p else "0").split(".")[:3])
        return v >= (0, 2, 0)
    except Exception:
        return False


_PLAYOUT_NARROWS = _playout_narrows()
_NAT_VCAPS = ("video/x-raw,format=%s,width=%d,height=%d,framerate=%d/%d,pixel-aspect-ratio=1/1,"
              "colorimetry=%s" % (_vfmt_list(), WIDTH, HEIGHT, FPS_NUM, FPS_DEN, _GST_COLORIMETRY))


def _nat_vcaps_for(st0):
    """Caps de sortie d'une tête. Une source qui déclare DÉJÀ la matrice BT.709, en plage limitée ou
    inconnue (« 0:3:0:0 », « 2:3:5:1 »…), garde SA colorimétrie : videoconvert passe alors en
    transparence. Imposer la chaîne « bt709 » à la lettre lui faisait refaire une conversion
    complète, mathématiquement neutre — 1 cœur en DNxHR UHD et 31 images neuves/s au lieu de 50
    (mesuré le 2026-10-11, sortie identique au pixel près). Toute autre source (BT.601, BT.2020,
    plage pleine, colorimétrie absente) reste convertie vers ce que le flowDef annonce."""
    c = st0.get_string("colorimetry") if st0 is not None and st0.has_field("colorimetry") else None
    if c is None and st0 is not None and _GST_COLORIMETRY == "bt709":
        # Colorimétrie NON DÉCLARÉE par la source : GStreamer la DEVINE d'après la hauteur —
        # BT.601 en SD, BT.709 en HD, BT.2020 au-delà de 1080 lignes. En SD, la deviner BT.601 et
        # convertir vers la sortie est juste ; en UHD, BT.2020 n'est qu'une supposition, et
        # convertir changeait les couleurs d'une source très probablement BT.709 (et coûtait la
        # conversion). Règle : une source HD/UHD non déclarée est tenue pour être DÉJÀ dans la
        # colorimétrie de sortie — aucune conversion (décision du 2026-10-11, réversible ici).
        ok, h = st0.get_int("height")
        if ok and h >= 720:
            return _NAT_VCAPS.replace(",colorimetry=%s" % _GST_COLORIMETRY, "")
    keep = False
    if c and _GST_COLORIMETRY == "bt709":
        if c == "bt709":
            keep = True
        else:
            parts = c.split(":")
            keep = len(parts) == 4 and parts[1] == "3" and parts[0] in ("0", "2")
    return _NAT_VCAPS if not keep else _NAT_VCAPS.replace("colorimetry=%s" % _GST_COLORIMETRY, "colorimetry=%s" % c)


# File de trames décodées PAR TÊTE dans l'élément, bornée en OCTETS et pas seulement en trames.
# Une demi-seconde est confortable en HD (25 × 4 Mo), ruineuse en UHD (25 × 16,6 Mo = 415 Mo par
# tête, deux têtes) : mesuré 2026-10-11, un player UHD atteignait sa limite de 2 Go et le
# décodeur AVC 4:2:2 n'y sortait plus une image. Plancher de 3 trames (6 jusqu'en 0.29.2 : il
# l'emportait sur la borne en octets en UHD 10 bits — 200 Mo par tête ; à 3, aucun créneau manqué
# de plus au banc du 2026-10-11).
_NAT_QUEUE_BYTES = 128 << 20


def _weave_for(st0):
    """Sortie ENTRELACÉE depuis une source PROGRESSIVE à cadence double (50p → 25i, 59,94p →
    29,97i) : `interlace` tisse deux images successives en une trame — un champ par image, comme
    une caméra entrelacée. Sans lui, videorate gardait une image sur deux : le mouvement perdait
    la moitié de sa résolution temporelle et un événement n'y tombait qu'à 40 ms près (bip 20 ms
    avant le flash sur le bus, mesuré le 2026-10-11). Chaîne vide dans tous les autres cas."""
    if not SCAN.startswith("interlaced") or st0 is None:
        return ""
    if (st0.get_string("interlace-mode") or "progressive") != "progressive":
        return ""
    ok, n, d = st0.get_fraction("framerate")
    if not ok or not n or not d:
        return ""
    if abs((n / float(d)) - 2.0 * FPS_NUM / float(FPS_DEN)) > 0.01 * FPS_NUM / float(FPS_DEN):
        return ""
    return "interlace field-pattern=1:1 top-field-first=%s ! " % ("true" if SCAN == "interlaced_tff" else "false")


def _native_queue_frames():
    samples = WIDTH * HEIGHT * {{"420": 1.5, "422": 2.0, "444": 3.0}}.get(CHROMA, 2.0)
    frame = samples * (2 if BIT_DEPTH > 8 else 1)
    return int(max(3, min(max(4, FPS_NUM // max(1, FPS_DEN) // 2), _NAT_QUEUE_BYTES // frame)))


def _native_start():
    """Pipeline permanent + élément + fil de synchronisation. Une fois, au démarrage."""
    pipe = Gst.Pipeline.new("playout")
    po = Gst.ElementFactory.make("bobiplayout", "po")
    po.set_property("domain", bobimxl.DEFAULT_DOMAIN)
    # Noms de flux historiques (<hostname>, _audio, _anc_1, _anc_2) : les consommateurs n'ont rien à changer.
    po.set_property("video-flow-def", bobimxl.build_flow_def(
        VIDEO_SHM, WIDTH, HEIGHT, CHROMA, BIT_DEPTH, FPS_NUM, FPS_DEN, interlace=SCAN, **_SLICE_KW))
    po.set_property("audio-flow-def", bobimxl.build_audio_flow_def(AUDIO_SHM, A_CHANNELS, A_SAMPLE_RATE))
    # Élément d'avant bobi-media 0.26 : pas de sortie monitoring (la matrice n'en propose pas).
    _nat["monitor"] = po.find_property("monitor-route") is not None
    if _nat["monitor"]:
        po.set_property("monitor-flow-def", bobimxl.build_audio_flow_def(MONITOR_SHM, 2, A_SAMPLE_RATE))
    po.set_property("anc1-flow-def", bobimxl.build_data_flow_def(ANC0_SHM, FPS_NUM, FPS_DEN))
    po.set_property("anc2-flow-def", bobimxl.build_data_flow_def(ANC1_SHM, FPS_NUM, FPS_DEN))
    opts = bobimxl._flow_options()
    if opts:
        po.set_property("writer-options", opts.decode() if isinstance(opts, bytes) else str(opts))
    po.set_property("queue-frames", _native_queue_frames())
    pipe.add(po)
    pipe.get_bus().set_sync_handler(_native_stream_status)
    if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        log("moteur natif : le pipeline refuse de démarrer", "error")
    _nat["pipe"], _nat["po"] = pipe, po
    threading.Thread(target=_native_bus, daemon=True).start()
    log("moteur NATIF : bobiplayout en service (%dx%d %d/%d %s, %s bits)" % (
        WIDTH, HEIGHT, FPS_NUM, FPS_DEN, SCAN, BIT_DEPTH), "info")
    _supervised(_native_sync)


# Priorité des fils de DÉCODAGE abaissée : la grille de sortie (fil Rust de l'élément, hors
# GstTask) doit passer devant eux. Une tête qui s'ouvre lance démuxeur, décodeur et une file
# par piste sur les quelques cœurs du conteneur, et la grille, privée de CPU, sautait un
# créneau (0 à 2 par chargement, mesuré 2026-10-11 sur 3 cœurs). Abaisser est permis sans
# privilège, relever ne l'est pas — d'où ce sens-là. Les fils internes de libav, créés par le
# fil de streaming du décodeur, héritent de sa priorité.
_STREAM_NICE = 5


def _native_stream_status(_bus, msg):
    if msg.type == Gst.MessageType.STREAM_STATUS:
        try:
            kind, _owner = msg.parse_stream_status()
            if kind == Gst.StreamStatusType.ENTER:     # posté DEPUIS le fil qui démarre
                os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), _STREAM_NICE)
        except Exception:
            pass
    return Gst.BusSyncReply.PASS


def _native_bus():
    """Erreurs et avertissements du pipeline → journal (ils étaient perdus dans le moteur Python)."""
    bus = _nat["pipe"].get_bus()
    while True:
        msg = bus.timed_pop_filtered(500 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.WARNING)
        if msg is None:
            continue
        err, dbg = msg.parse_error() if msg.type == Gst.MessageType.ERROR else msg.parse_warning()
        src = msg.src.get_name() if msg.src else "?"
        # Erreur d'une tête EN COURS DE RETRAIT : ses pads de sortie sont libérés d'abord (cf.
        # _native_remove_deck), et ce qui pousse encore reçoit « not-negotiated » — attendu, pas une
        # panne. Vu sur les têtes Avid (une source par piste), le 2026-10-11.
        o, retiring = msg.src, False
        while o is not None:
            if o.get_name() in _nat["retiring"]:
                retiring = True
                break
            o = o.get_parent()
        if retiring:
            log("tête retirée, %s : %s" % (src, err.message), "debug")
            continue
        _log_engine("%s (%s) : %s" % ("ERREUR" if msg.type == Gst.MessageType.ERROR else "avert.", src, err.message))
        # La RAISON (« streaming stopped, reason not-linked »…) n'est que dans le texte de débogage.
        why = (dbg or "").strip().splitlines()[-1:] if dbg else []
        log("gstreamer %s [%s] : %s%s" % ("erreur" if msg.type == Gst.MessageType.ERROR else "avertissement",
                                           src, err.message, (" — " + why[0]) if why else ""), "warning")


def _native_add_deck(uri, seek, rate, stop_s):
    """Crée une tête : uridecodebin → branches vers les pads de l'élément, puis seek si besoin.
    Renvoie son nom, ou None si le fichier ne donne rien en 8 s. Bloquant : à appeler hors du
    fil de synchronisation (et hors des verrous)."""
    po, pipe = _nat["po"], _nat["pipe"]
    with _nat["lock"]:
        _nat["seq"] += 1
        name = "D%d" % _nat["seq"]
    avid = uri.startswith(_AVID_SCHEME)
    if avid:
        gpath = Gst.uri_get_location("file://" + uri[len(_AVID_SCHEME):])
        # Position et point de sortie posés à la CRÉATION des sources : pas de seek (cf. bobigrowsrc).
        dec, gsrcs = _avid_head(name, gpath, seek, stop_s if stop_s and stop_s > seek else None)
        if dec is None:
            _log_engine("tête %s : clip Avid sans deux images lisibles en 8 s (%s)" % (name, gpath))
            return None
    else:
        dec = Gst.ElementFactory.make("uridecodebin", "dec_" + name)
        dec.set_property("uri", uri)
        dec.connect("deep-element-added", _cap_decoder_threads)
        gpath, gsrcs = None, []
    info = {{"dec": dec, "bins": [], "pads": [], "video": False, "na": 0, "ready": threading.Event(),
            "vsrc": None, "built": threading.Event(), "gsrcs": gsrcs, "gpath": gpath, "avid": avid}}
    if uri.startswith(_GROW_SCHEME):
        # Fichier en cours d'enregistrement : la source est gardée pour lui dire quand il est clos.
        info["gpath"] = Gst.uri_get_location("file://" + uri[len(_GROW_SCHEME):])
        def _src_setup(_d, src):
            if src.get_factory() and src.get_factory().get_name() == "bobigrowsrc":
                info["gsrcs"].append(src)
        dec.connect("source-setup", _src_setup)
    _nat["decks"][name] = info

    def _on_pad(_d, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st0 = caps.get_structure(0) if caps and caps.get_size() else None
        kind = st0.get_name() if st0 else ""
        try:
            if kind.startswith("video/") and not info["video"]:
                info["video"] = True
                b = Gst.parse_bin_from_description(
                    "queue max-size-time=300000000 ! %s ! %svideorate ! "
                    "capsfilter caps=\"%s\"" % (_vconvert(), _weave_for(st0), _nat_vcaps_for(st0)), True)
                sp = po.request_pad_simple("video_" + name)
                info["vsrc"] = b
            elif kind.startswith("audio/"):
                if info.get("apad0") is None:
                    info["apad0"] = pad
                ok, ch = st0.get_int("channels")
                b = Gst.parse_bin_from_description(
                    "queue max-size-time=300000000 ! audioconvert ! audioresample ! capsfilter caps="
                    "\"audio/x-raw,format=F32LE,rate=%d,layout=interleaved,channels=%d\"" % (
                        A_SAMPLE_RATE, ch if ok and ch > 0 else 2), True)
                sp = po.request_pad_simple("audio_%s_%d" % (name, info["na"]))
                if info.get("abin0") is None:
                    info["abin0"] = b
                info["na"] += 1
            else:
                b = Gst.ElementFactory.make("fakesink", None)
                b.set_property("sync", False); b.set_property("async", False)
                sp = None
            pipe.add(b)
            b.sync_state_with_parent()
            if sp is not None:
                b.get_static_pad("src").link(sp)
                info["pads"].append(sp)
            pad.link(b.get_static_pad("sink"))
            info["bins"].append(b)
        except Exception as e:
            _log_engine("tête %s : pad %s non branché (%s)" % (name, kind, e))

    # Identifiants gardés pour DÉCONNECTER au retrait : la fermeture `_on_pad` tient `info`, qui
    # tient `dec` — un cycle qui passe par le côté C (fermeture GObject), donc invisible au
    # ramasse-miettes Python. Sans déconnexion, chaque tête retirée restait en mémoire avec son
    # décodeur et ses files (mesuré 2026-10-11 : +120 à +220 Mo par chargement, OOM à 2 Go).
    if avid:
        # Tête maison : ses pads existent déjà, branchés avant la mise en route.
        info["hids"] = []
        pipe.add(dec)
        for pn in ["video"] + ["audio_%d" % k for k in range(len(gsrcs) - 1)]:
            _on_pad(dec, dec.get_static_pad(pn))
        info["ready"].set()
    else:
        info["hids"] = [dec.connect("pad-added", _on_pad),
                        dec.connect("no-more-pads", lambda _d: info["ready"].set())]
        pipe.add(dec)
    dec.sync_state_with_parent()
    ok = info["ready"].wait(8.0)
    if ok and not info["video"] and info["na"] > 0:
        _native_black_video(name, info, _on_pad)
    info["built"].set()
    if not ok:
        _log_engine("tête %s : aucune piste exposée en 8 s (%s)" % (name, uri))
        _native_remove_deck(name)
        return None
    if info["vsrc"] is not None and (seek > 0 or abs(rate - 1.0) > 1e-6 or stop_s):
        start = int(max(0.0, seek) * Gst.SECOND)
        st_type, stop = ((Gst.SeekType.SET, int(stop_s * Gst.SECOND)) if stop_s and stop_s > seek
                         else (Gst.SeekType.NONE, 0))
        ev = Gst.Event.new_seek(float(rate), Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                Gst.SeekType.SET, start, st_type, stop)
        # Seek ENVOYÉ PAR LA BRANCHE VIDÉO : il remonte jusqu'au démuxeur, qui repositionne TOUTES
        # les pistes de la tête (un uridecodebin n'a pas de puits interne à qui l'adresser).
        # Tête Avid : départ et arrêt déjà posés sur ses sources (cf. _avid_head).
        if info.get("avid"):
            return name
        # Tête AUDIO SEUL : la branche vidéo est synthétique — le seek part par le décodeur audio
        # (il repositionne toutes les pistes), et la vidéo noire est recalée sur la même position.
        if info.get("black") is not None:
            if not info["abin0"].get_static_pad("src").send_event(ev):
                _log_engine("tête %s : seek audio refusé (%.2f s)" % (name, seek))
            seg_ev = Gst.Event.new_seek(1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH, Gst.SeekType.SET, start,
                                        Gst.SeekType.NONE, 0)
            info["black"].send_event(seg_ev)
            return name
        if not info["vsrc"].get_static_pad("src").send_event(ev):
            _log_engine("tête %s : seek refusé (%.2f s)" % (name, seek))
    return name


def _native_black_video(name, info, on_pad):
    """Média AUDIO SEUL (mp3, wav…) : une vidéo NOIRE synthétique donne l'horloge de présentation.
    L'élément s'ancre sur la première IMAGE d'une tête ; sans pad vidéo, la tête ne démarrait
    jamais et le média sortait MUET (mesuré le 2026-10-11 sur wav et mp3 : playing=False, niveaux
    nuls). La vidéo noire finit quand l'audio finit (EOS recopié), donc le clip aussi."""
    pipe = _nat["pipe"]
    vts = Gst.ElementFactory.make("videotestsrc", None)
    vts.set_property("pattern", "black")
    # État VERROUILLÉ jusqu'au branchement : au premier chargement, le pipeline achevait le
    # changement d'état asynchrone de la tête et faisait passer TOUS ses enfants en lecture — la
    # source noire partait avant d'être reliée (« not-linked ») et la tête restait muette.
    vts.set_locked_state(True)
    pipe.add(vts)
    info["black"] = vts
    on_pad(None, vts.get_static_pad("src"))
    info["bins"].append(vts)
    vts.set_locked_state(False)
    # Fin : la vidéo noire s'arrête à la date du DERNIER échantillon audio, pas à l'arrivée de la
    # fin de l'audio — l'élément tient jusqu'à 4 s d'audio d'avance, et recopier l'EOS tout de
    # suite coupait le clip 4 s trop tôt (aussitôt après un seek près de la fin, mesuré).
    end = {{"t": None, "eos": False, "sent": False}}
    ap = info.get("apad0")
    if ap is not None:
        def _apr(_p, pinfo):
            if pinfo.type & Gst.PadProbeType.BUFFER:
                b = pinfo.get_buffer()
                if b.pts != Gst.CLOCK_TIME_NONE:
                    t = b.pts + (b.duration if b.duration != Gst.CLOCK_TIME_NONE else 0)
                    end["t"] = t if end["t"] is None else max(end["t"], t)
            else:
                ev = pinfo.get_event()
                if ev is not None and ev.type == Gst.EventType.EOS:
                    end["eos"] = True
                elif ev is not None and ev.type == Gst.EventType.FLUSH_STOP:
                    end.update(t=None, eos=False, sent=False)
            return Gst.PadProbeReturn.OK
        ap.add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM | Gst.PadProbeType.EVENT_FLUSH, _apr)

        def _vpr(_p, pinfo):
            b = pinfo.get_buffer()
            if end["eos"] and end["t"] is not None and b.pts != Gst.CLOCK_TIME_NONE and b.pts >= end["t"]:
                if not end["sent"]:
                    end["sent"] = True
                    threading.Thread(target=vts.send_event, args=(Gst.Event.new_eos(),), daemon=True).start()
                return Gst.PadProbeReturn.DROP
            return Gst.PadProbeReturn.OK
        vts.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, _vpr)
    vts.sync_state_with_parent()
    log("tête %s : média sans vidéo — image noire, l'horloge suit l'audio" % name, "info")


def _native_remove_deck(name):
    info = _nat["decks"].pop(name, None)
    if not info:
        return
    with _nat["lock"]:
        _nat["removing"] += 1
    try:
        _native_remove_deck_body(name, info)
    finally:
        with _nat["lock"]:
            _nat["removing"] -= 1


def _native_remove_deck_body(name, info):
    # Une tête PRÉPARÉE (armée) peut être retirée pendant sa construction — changement de fichier
    # pendant qu'elle s'ouvre. Passer à NULL pendant que l'ajout la fait monter en PLAYING laissait
    # le décodeur en PAUSED au moment de sa destruction (GStreamer-CRITICAL, vu en UHD).
    info["built"].wait(10.0)
    po, pipe = _nat["po"], _nat["pipe"]
    # Pads RELÂCHÉS AVANT le passage à NULL, jamais après : le fil de streaming de la tête est
    # le plus souvent BLOQUÉ dans l'élément (file pleine → contre-pression), et passer à NULL
    # attend ce fil. Le relâchement, lui, marque la tête retirée et le réveille (Flushing).
    # Dans l'ordre inverse le retrait se figeait pour toujours — la tête restait dans le
    # pipeline avec décodeur et files (mesuré 2026-10-11 : +6 à +36 éléments et +150 Mo par
    # chargement, OOM du conteneur à 2 Go au 4e fichier). Pas de unlink explicite : une file
    # dont le pad aval disparaît rend Flushing, alors qu'un pad délié poste une ERREUR.
    names = {{e.get_name() for e in [info["dec"]] + info["bins"]}}
    _nat["retiring"] |= names
    for sp in info["pads"]:
        try: po.release_request_pad(sp)
        except Exception: pass
    for e in [info["dec"]] + info["bins"]:
        try: e.set_state(Gst.State.NULL)
        except Exception: pass
    for e in [info["dec"]] + info["bins"]:
        try: pipe.remove(e)
        except Exception: pass
    # Les messages d'erreur arrivent après coup : les noms restent « en retrait » 10 s.
    threading.Timer(10.0, lambda: _nat["retiring"].difference_update(names)).start()
    for h in info.get("hids", []):
        try: info["dec"].disconnect(h)
        except Exception: pass
    try:
        log("tête %s retirée : réf. décodeur=%d branches=%s" % (
            name, info["dec"].__grefcount__, [b.__grefcount__ for b in info["bins"]]), "debug")
        info["dec"].weak_ref(lambda n=name: log("tête %s finalisée" % n, "debug"))
    except Exception as e:
        _log_engine("diag tête %s : %s" % (name, e))
    info.clear()
    # Rendre au système ce que la tête a libéré dans les tas (cf. seuil mmap, en tête de fichier).
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def _native_drop_others(keep):
    """Retire toutes les têtes sauf `keep` (en tâche de fond : un passage à NULL peut durer)."""
    for n in list(_nat["decks"]):
        if n not in keep:
            threading.Thread(target=_native_remove_deck, args=(n,), daemon=True).start()


def _native_deck_meta(name, path, in_s, out_s, idx):
    """TC embarqué, fin du clip et durée après (décompte antenne) → l'élément."""
    tcf = _probe_tc(path)
    g = _growing_info(path) if path and not path.startswith(("http://", "https://")) else None
    # En cours d'enregistrement, la fin n'est pas connue : pas de décompte sur une fin provisoire.
    d = 0.0 if (g and g["recording"]) else _dur_cached(path)
    end = out_s if out_s else d
    with state_lock:
        after = _antenna_after_locked(idx)
    _nat["po"].set_property("deck-meta", "%s|%d|%.4f|%.4f" % (name, tcf, end if end else -1.0, after))
    return tcf


def _antenna_after_locked(idx):
    """Durée de ce qui SUIT l'item `idx` jusqu'à la cible du décompte (sous state_lock)."""
    pl = state["playlist"]
    if not pl or idx < 0:
        return 0.0
    target = state["antenna_tc"].get("target") or "playlist_end"
    cur = pl[idx] if 0 <= idx < len(pl) else None
    if target == "next_pause" and cur and cur.get("pause"):
        return 0.0
    rem = 0.0
    for j in range(idx + 1, len(pl)):
        it = pl[j]
        d = _dur_cached(_resolve_path(it["file"]))
        rem += max(0.0, (it.get("out") or d) - (it.get("in") or 0.0))
        if target == "next_pause" and it.get("pause"):
            break
    return rem


def _native_restart():
    """Pendant natif de restart() : nouvelle tête à la position demandée, mise à l'antenne. La
    sortie ne s'interrompt pas : l'élément tient la dernière image jusqu'à la 1re trame neuve."""
    with state_lock:
        f, seek, speed = state["file"], state["seek"], state["speed"]
        ip, op, idx = state["in_point"], state["out_point"], state["pl_index"]
        state["gen"] += 1
        gen = state["gen"]
        state["_base"] = float(seek or 0.0)
    po = _nat["po"]
    path = _resolve_path(f)
    uri = _to_uri(path)
    armed = _nat["armed"]
    _nat["armed"] = None
    _nat["sig"] = None
    po.set_property("next-deck", "")
    # Pendant la préparation de la nouvelle tête, le fil de synchronisation ne touche ni à la pause
    # ni au cue : sinon il les appliquait à l'ANCIENNE tête (un pas à pas avançait d'une seule
    # image, sur l'ancienne, et la nouvelle restait en pause sans montrer la sienne).
    _nat["restarting"] += 1
    try:
        # La tête PRÉPARÉE (boucle, clip suivant) ne servira plus : retirée AVANT de créer la
        # nouvelle, sinon trois têtes coexistaient le temps du chargement — en UHD, au-delà des
        # 2 Go du conteneur (player tué par le noyau au changement de fichier, mesuré le
        # 2026-10-11). DANS la garde ci-dessus : ce retrait peut durer, et hors d'elle le cue d'un
        # pas à pas s'appliquait à l'ancienne tête (+1 image au lieu de +10, vu au banc).
        if armed:
            _native_remove_deck(armed["name"])
        _native_restart_body(f, seek, speed, ip, op, idx, gen, po, path, uri)
    finally:
        _nat["restarting"] -= 1


def _native_restart_body(f, seek, speed, ip, op, idx, gen, po, path, uri):
    if not uri:
        po.set_property("active-deck", "")
        _native_drop_others(set())
        engine["gen"] = gen
        return
    stop_s = op if (op is not None and (ip is None or op > (ip or 0))) else None
    name = _native_add_deck(uri, float(seek or 0.0), _norm_speed(speed), stop_s)
    if name is None:
        engine["gen"] = gen
        return
    tcf = _native_deck_meta(name, path, ip, op, idx)
    with state_lock:
        state["_clip_tc"] = tcf
    po.set_property("speed", float(_norm_speed(speed)))
    # Fin de clip ARMÉE seulement quand l'élément a montré que la nouvelle tête n'est pas finie :
    # son `eos` peut encore porter la fin de l'ANCIENNE tête pendant un créneau, et le fil de
    # synchronisation la prenait pour celle du clip qu'on vient de charger — action de fin
    # déclenchée sur un clip qui joue, et en playlist un clip sauté (mesuré le 2026-10-11 : tout
    # chargement après un clip allé au bout ; l'élément ≥ bobi-media 0.22 l'efface aussitôt).
    _nat["eos_deck"] = name
    _nat["eos_wait"] = name
    po.set_property("active-deck", name)
    _nat["active"] = name
    _native_drop_others({{name}})
    engine["gen"] = gen
    with metrics_lock:
        metrics["eof"] = False
        metrics["position"] = float(seek or 0.0)
        metrics["has_video"] = _nat["decks"].get(name, {{}}).get("video", False)
    _update_source_format(f)
    log("player restart (natif) gen=%d tête=%s file=%r seek=%s speed=%s" % (gen, name, f, seek, speed), "info")


def _predict_next():
    """Ce que fera la fin du clip courant, SANS rien modifier (miroir de _handle_eof) :
    (fichier, in, out, idx, mises à jour d'état) — ou None si la fin fige / noircit / s'arrête."""
    with state_lock:
        if float(state["speed"]) != 1.0:
            return None
        pl = list(state["playlist"]); idx = state["pl_index"]
        cur = pl[idx] if 0 <= idx < len(pl) else None
        ip, op = state["in_point"], state["out_point"]
        same = lambda: (state["file"], ip, op, idx, {{"seek": ip or 0.0, "paused": False}})
        if cur and cur.get("loop"):
            return (cur["file"], cur.get("in"), cur.get("out"), idx, {{"seek": cur.get("in") or 0.0, "paused": False}})
        if idx >= 0 and state["pl_auto"] and pl and cur and cur.get("pause"):
            return None
        if idx >= 0 and state["pl_auto"] and pl:
            nxt = idx + 1
            if nxt >= len(pl):
                nxt = 0 if state["pl_loop"] else None
            if nxt is not None:
                it = pl[nxt]
                return (it["file"], it.get("in"), it.get("out"), nxt,
                        {{"pl_index": nxt, "file": it["file"], "in_point": it.get("in"),
                         "out_point": it.get("out"), "seek": it.get("in") or 0.0, "paused": False}})
            return same() if state["end_action"] == "loop" else None
        if ip is not None and op is not None and state["range_loop"]:
            return same()
        if state["loop"] and idx < 0 and op is None:
            return same()
        return same() if state["end_action"] == "loop" else None


def _predict_sig():
    """Empreinte de ce dont dépend la prédiction : si elle change, la tête armée est périmée."""
    with state_lock:
        pl = state["playlist"]
        return (state["file"], state["pl_index"], tuple((i.get("file"), i.get("in"), i.get("out"),
                i.get("loop"), i.get("pause")) for i in pl), state["pl_auto"], state["pl_loop"],
                state["loop"], state["range_loop"], state["in_point"], state["out_point"],
                state["end_action"], float(state["speed"]))


def _native_arm():
    """Prépare la tête qui prendra l'antenne à la fin du clip courant (en tâche de fond)."""
    pred = _predict_next()
    sig = _predict_sig()
    _nat["sig"] = sig
    if not pred:
        return
    f, ip, op, idx, updates = pred
    path = _resolve_path(f)
    uri = _to_uri(path)
    if not uri:
        return
    stop_s = op if (op is not None and (ip is None or op > (ip or 0))) else None
    name = _native_add_deck(uri, float(ip or 0.0), 1.0, stop_s)
    if name is None:
        return
    if _nat["sig"] != sig or _nat["armed"] is not None:
        _native_remove_deck(name)            # l'état a bougé pendant la préparation
        return
    tcf = _native_deck_meta(name, path, ip, op, idx)
    _nat["armed"] = {{"name": name, "updates": updates, "tc": tcf, "file": f}}
    _nat["po"].set_property("next-deck", name)
    log("tête %s armée : %s (in %s, out %s)" % (name, os.path.basename(f), ip, op), "debug")


def _native_on_switch(newname):
    """L'élément a mis la tête ARMÉE à l'antenne : l'état du player suit, sans restart()."""
    armed = _nat["armed"]
    _nat["armed"] = None
    _nat["sig"] = None
    old = _nat["active"]
    _nat["active"] = newname
    _nat["eos_deck"] = None
    if armed and armed["name"] == newname:
        with state_lock:
            state.update(armed["updates"])
            state["gen"] += 1
            state["_base"] = float(armed["updates"].get("seek") or 0.0)
            state["_clip_tc"] = armed["tc"]
            gen = state["gen"]; f = state["file"]
        engine["gen"] = gen
        with metrics_lock:
            metrics["eof"] = False
            metrics["has_video"] = _nat["decks"].get(newname, {{}}).get("video", False)
        _update_source_format(f)
        log("bascule sans trou → tête %s (%s)" % (newname, os.path.basename(f)), "info")
    if old and old != newname:
        threading.Thread(target=_native_remove_deck, args=(old,), daemon=True).start()


def _native_sync():
    """État du player → élément ; compteurs de l'élément → métriques ; fin de clip ; armement."""
    po = _nat["po"]
    sent = {{}}
    def _set(k, v):
        if sent.get(k) != v:
            po.set_property(k, v)
            sent[k] = v
    arming = [False]
    last_extra_t = 0.0
    last_grow_t = 0.0
    while True:
        time.sleep(0.01)
        if time.time() - last_grow_t > 0.5:
            last_grow_t = time.time()
            _native_follow_growing()
        with state_lock:
            paused, cue, speed = state["paused"], state.get("cue"), float(state["speed"])
            ea = state["end_action"]
            au = state["audio"]
            route = ",".join(str(int(x)) for x in au.get("route") or [])
            gains = ",".join("%.3f" % float(x) for x in au.get("gain") or [])
            mute = ",".join("1" if x else "0" for x in au.get("mute") or [])
            solo = ",".join("1" if x else "0" for x in au.get("solo") or [])
            mon = ",".join(str(int(x)) for x in au.get("monitor") or [1, 2])
            amode = state["antenna_tc"].get("mode") or "up"
        with metrics_lock:
            eof = metrics.get("eof", False)
        _set("audio-route", route); _set("audio-gains", gains)
        # SOLO = écoute sur le flux monitoring (élément ≥ bobi-media 0.27). Un élément plus ancien
        # en faisait un solo d'ANTENNE (les autres sorties coupées) : on ne le lui transmet pas.
        _set("audio-mute", mute); _set("audio-solo", solo if _nat.get("monitor") else "")
        if _nat.get("monitor"):
            _set("monitor-route", mon)
        _set("antenna-mode", amode)
        _set("hold-black", bool(ea == "black" and eof))
        if _nat["restarting"]:
            pass
        elif cue:
            if not sent.get("_cue"):
                po.set_property("paused", False); sent["paused"] = False
                po.set_property("cue", True); sent["_cue"] = True
            elif not po.get_property("cue"):
                # L'élément a montré l'image puis s'est mis en pause tout seul : l'état suit.
                with state_lock:
                    state["cue"] = False; state["paused"] = True
                sent["_cue"] = False; sent["paused"] = True
        else:
            sent["_cue"] = False
            _set("paused", bool(paused))
        if time.time() - last_extra_t > 0.5:          # OP-47 : texte modifiable à chaud
            last_extra_t = time.time()
            op47 = _op47_paquet()
            extra = "[]" if op47 is None else json.dumps([{{"did": op47["did"], "sdid": op47["sdid"],
                    "line": op47["line"], "hori": op47["hori"], "udw": bytes(op47["udw"]).hex()}}])
            _set("anc-extra", extra)
        # Compteurs de l'élément → métriques (mêmes clés que le moteur Python).
        tracks = [int(x) for x in (po.get_property("audio-tracks") or "").split(",") if x.strip()]
        with metrics_lock:
            metrics["position"] = round(po.get_property("position"), 3)
            metrics["playing"] = po.get_property("playing")
            metrics["fps"] = round(po.get_property("fps"), 1)
            metrics["fresh_fps"] = round(po.get_property("fresh-fps"), 1)
            metrics["slots_missed"] = po.get_property("slots-missed")
            metrics["repeated_frames"] = po.get_property("repeated-frames")
            metrics["deck_switches"] = po.get_property("deck-switches")
            metrics["levels"] = [float(x) for x in (po.get_property("audio-levels") or "").split(",") if x]
            metrics["audio_tracks"] = tracks
            metrics["engine"] = "native"
            metrics["armed"] = (_nat["armed"] or {{}}).get("name")
            metrics["active_deck"] = _nat["active"]
            metrics["decks"] = sorted(_nat["decks"])
            # Éléments du pipeline : doit rester ≈ constant au fil des chargements (une tête
            # retirée qui y resterait garderait décodeur et files en mémoire).
            metrics["pipeline_children"] = _nat["pipe"].get_children_count()
        engine["atracks"] = [{{"sink": None, "ch": c}} for c in tracks]
        # Bascule faite par l'élément vers la tête armée.
        act = po.get_property("active-deck")
        if act and act != _nat["active"]:
            _native_on_switch(act)
        # Fin de clip SANS tête armée prête : l'action de fin classique (_handle_eof).
        eos = po.get_property("eos")
        if _nat.get("eos_wait") and _nat["eos_wait"] == _nat["active"] and not eos:
            _nat["eos_wait"] = None; _nat["eos_deck"] = None
        if eos and _nat["active"] and _nat["eos_deck"] != _nat["active"] \
                and _nat["armed"] is None:
            _nat["eos_deck"] = _nat["active"]
            threading.Thread(target=_handle_eof, args=(engine["gen"],), daemon=True).start()
        # Armement : la tête suivante se prépare pendant que l'active joue.
        if _nat["active"] and not arming[0] and not _nat["restarting"] and abs(speed - 1.0) < 1e-6:
            if _nat["armed"] is not None and _predict_sig() != _nat["sig"]:
                stale = _nat["armed"]["name"]; _nat["armed"] = None; _nat["sig"] = None
                po.set_property("next-deck", "")
                threading.Thread(target=_native_remove_deck, args=(stale,), daemon=True).start()
            # Préparer la tête suivante seulement quand l'ancienne est RÉELLEMENT retirée (mémoire
            # rendue) : juste après une bascule, son retrait tourne encore — trois têtes à la fois.
            if _nat["armed"] is None and _nat["sig"] != _predict_sig() and not _nat["removing"] \
                    and len(_nat["decks"]) <= 1:
                arming[0] = True
                def _job():
                    try: _native_arm()
                    finally: arming[0] = False
                threading.Thread(target=_job, daemon=True).start()


def _native_follow_growing():
    """Têtes lisant un fichier en cours d'enregistrement : durée atteinte → métriques ; fichier clos
    par le recorder → la source le sait, et sa fin redevient une fin de clip."""
    active = _nat["active"]
    for name, info in list(_nat["decks"].items()):
        gp, gss = info.get("gpath"), info.get("gsrcs") or []
        if not gp:
            continue
        g = _growing_info(gp)
        rec_on = bool(g and g["recording"])
        gs = gss[0] if gss else None
        if gss and not rec_on and any(x.get_property("growing") for x in gss):
            for x in gss:
                x.set_property("growing", False)
            log("%s : enregistrement clos, la fin du fichier est désormais la fin du clip" % os.path.basename(gp), "info")
        if name == active:
            with metrics_lock:
                metrics["recording_source"] = rec_on
                if g:
                    metrics["duration"] = g["duration"]
                metrics["behind_live_s"] = (round(max(0.0, g["duration"] - metrics.get("position", 0.0)), 2)
                                            if rec_on and g else None)
                metrics["growing_idle"] = bool(gs is not None and rec_on and not gs.get_property("growing"))


def _native_antenna_reset():
    if _nat["po"] is not None:
        _nat["po"].set_property("antenna-reset", True)


def _audio_sources():
    """Canaux SOURCE du clip courant, numérotés 1..N : piste 1 d'abord. Libellé « P3 » pour une
    piste mono, « P2.1 » pour le 1er canal d'une piste multicanal."""
    out = []
    for t, tr in enumerate(list(engine.get("atracks") or [])):
        for c in range(tr["ch"]):
            out.append({{"index": len(out) + 1, "track": t + 1, "channel": c + 1,
                         "label": ("P%d" % (t + 1)) if tr["ch"] == 1 else ("P%d.%d" % (t + 1, c + 1))}})
    return out



# ─── scrub thumbnail (binaire JPEG via le proxy plugin) ───────────────────────
# ─── VIGNETTES : une image de référence par média, stockée sur le volume ─────────────────────
# `.thumbs/<chemin du média>.jpg` à la racine du volume média (le volume est local au nœud : la
# vignette vit avec son média, partagée par tout ce qui lit ce volume), plus un `.json` qui dit
# d'où elle vient. Calculée UNE fois (480×270), recalculée seulement si le média change — sauf si
# l'exploitant l'a choisie (`custom`) : un choix humain ne s'écrase pas. Une image à un instant
# quelconque (aperçu au survol, choix de la vignette) reste calculée à la demande, sans stockage.
# ⚠ Depuis 0.36 la vignette d'un média de la BASE vient de l'orchestrateur (registre des médias) ;
# celle-ci ne sert plus que de cache pour les fichiers hors base (récents, adresse libre).
THUMB_DIR = os.path.join(MEDIA_ROOT, ".thumbs")
THUMB_W = 480
_thumb_lock = threading.Lock()


def _poster_paths(full):
    rel = os.path.relpath(full, MEDIA_ROOT)
    base = os.path.join(THUMB_DIR, rel)
    return base + ".jpg", base + ".json"


def _poster_meta(full):
    try:
        with open(_poster_paths(full)[1], "r", encoding="utf-8") as fo:
            return json.load(fo)
    except (OSError, ValueError):
        return None


def _poster_version(full):
    """Jeton de version de la vignette stockée (pour le cache du navigateur), ou None si à refaire."""
    m = _poster_meta(full)
    if not m:
        return None
    if not m.get("custom"):
        try:
            st = os.stat(full)
        except OSError:
            return None
        if (m.get("size"), m.get("mtime")) != (st.st_size, int(st.st_mtime)):
            return None
    return str(m.get("v") or "")


def _grab_jpeg(path, t, width):
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(max(0.0, float(t))),
             "-i", path, "-frames:v", "1", "-vf", "scale=%d:-2" % width, "-q:v", "4", "-f", "mjpeg", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        return out.stdout or None
    except Exception:
        return None


def _poster_default_t(full):
    """Instant par défaut : 10 % du média, borné à [0 ; 5 s] — la première image est souvent noire."""
    inf = _info_cached(full) or {{}}
    d = float(inf.get("duration") or 0.0)
    return min(5.0, d * 0.1) if d > 0 else 1.0


def _poster_make(full, t=None, custom=False):
    """(Re)calcule et STOCKE la vignette de `full` à l'instant t. Renvoie les octets, ou None."""
    if t is None:
        t = _poster_default_t(full)
    data = _grab_jpeg(full, t, THUMB_W)
    if not data:
        return None
    jpg, meta = _poster_paths(full)
    try:
        st = os.stat(full)
        os.makedirs(os.path.dirname(jpg), exist_ok=True)
        with _thumb_lock:
            with open(jpg + ".tmp", "wb") as fo:
                fo.write(data)
            os.replace(jpg + ".tmp", jpg)
            with open(meta + ".tmp", "w", encoding="utf-8") as fo:
                json.dump({{"t": round(float(t), 3), "custom": bool(custom), "size": st.st_size,
                            "mtime": int(st.st_mtime), "v": "%x" % int(time.time() * 1000)}}, fo)
            os.replace(meta + ".tmp", meta)
    except OSError as e:
        log("vignette non enregistrée (%s) : %s" % (os.path.relpath(full, MEDIA_ROOT), e), "warning")
    return data


def _poster(f):
    """Vignette de référence d'un média : la stockée si elle est à jour, sinon calculée et stockée."""
    full = _resolve_path(f)
    if not full or full.startswith(("http://", "https://")) or not os.path.isfile(full):
        return None
    g = _growing_info(full)
    if g and g.get("recording"):
        return _grab_jpeg(full, 1.0, THUMB_W)          # fichier qui grandit : pas de stockage
    if _poster_version(full):
        try:
            with open(_poster_paths(full)[0], "rb") as fo:
                return fo.read()
        except OSError:
            pass
    m = _poster_meta(full) or {{}}
    # Média modifié : la vignette choisie par l'exploitant est refaite au MÊME instant.
    return _poster_make(full, m.get("t") if m.get("custom") else None, custom=bool(m.get("custom")))


# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
from http.server import HTTPServer, BaseHTTPRequestHandler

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
        if path == "/pl_entries":
            # Entrées de la playlist courante pour le sélecteur d'action « aller à l'entrée N ».
            with state_lock: pl = list(state["playlist"])
            items = [{{"value": i,
                       "label": (os.path.basename(it.get("file") or "") or ("Entrée %d" % (i + 1)))}}
                     for i, it in enumerate(pl)]
            return self._reply(200, {{"items": items}})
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
                "playing": m["playing"], "fps": m["fps"], "fresh_fps": m.get("fresh_fps", 0.0),
                "slots_missed": m.get("slots_missed", 0),
                "position": m.get("position", 0.0), "duration": m.get("duration", 0.0),
                "speed": s["speed"], "eof": m.get("eof", False),
                "in_point": s["in_point"], "out_point": s["out_point"],
                "range_loop": s["range_loop"],
                "playlist": pl_out, "pl_index": s["pl_index"],
                "pl_auto": s["pl_auto"], "pl_loop": s["pl_loop"],
                "end_action": s["end_action"], "audio": s["audio"],
                "monitor_output": bool(_nat.get("monitor")),
                "audio_sources": _audio_sources(),
                "audio_source_count": len(_audio_sources()),   # condition de macro (« clip à 16 pistes »)
                "audio_tracks": m.get("audio_tracks", []), "has_video": m.get("has_video", True),
                "antenna_tc": s["antenna_tc"],
                "levels": m.get("levels", [0.0]*A_CHANNELS),
                "source": m.get("source"),
                "output": {{"width": WIDTH, "height": HEIGHT, "fps": FPS, "scan": SCAN}},
                "format_warning": m.get("format_warning", ""),
                "ext_copy": {{k: v for k, v in _ext.items() if k != "t0"}},
                "video_max_gap_ms": m.get("video_max_gap_ms", 0.0),
                # Lecture en différé d'un fichier en cours d'enregistrement : `duration` croît,
                # `behind_live_s` = retard sur ce qui est déjà écrit (conditions de macro).
                "recording_source": m.get("recording_source", False),
                "behind_live_s": m.get("behind_live_s"),
                "growing_stalled": m.get("growing_idle", False),
                "media_root": MEDIA_ROOT,
                "log_level": LOG_LEVEL,   # lisible en condition de macro
                "plugin_version": PLUGIN_VERSION,
                "mxl_lib": _mxl_lib_state()}})
        elif path == "/audio_sources":
            # Canaux source du clip courant + routage. `items` = liste d'options d'une action de
            # macro (0 = silence) : le sélecteur montre ce que porte VRAIMENT le fichier chargé.
            srcs = _audio_sources()
            with state_lock: route = list(state["audio"]["route"])
            items = [{{"value": 0, "label": "— (silence)"}}] + [
                {{"value": x["index"], "label": "%d · %s" % (x["index"], x["label"])}} for x in srcs]
            self._reply(200, {{"sources": srcs, "route": route, "outputs": A_CHANNELS, "items": items}})
        elif path == "/files":
            self._reply(200, {{"files": _list_files(), "media_root": MEDIA_ROOT}})
        elif path == "/library":
            # Bibliothèque de la console : fichiers du volume (avec la fiche technique déjà connue)
            # et récents. Les fiches manquantes se demandent par lots à /media_info.
            with state_lock:
                rec = list(_recent)
            self._reply(200, {{"files": _list_files(), "recent": rec, "media_root": MEDIA_ROOT,
                               "network": os.path.isdir(EXT_ROOT)}})
        elif path == "/browse":
            # Serveur réseau, UN niveau : ?path=<partage>/<dossier>
            rel = ((self._qs().get("path") or [""])[0] or "").strip()
            if not os.path.isdir(EXT_ROOT):
                self._reply(200, {{"available": False, "path": "", "dirs": [], "files": []}}); return
            r = _ext_browse(rel)
            if r is None:
                self._reply(404, {{"available": True, "error": "dossier introuvable", "path": rel}}); return
            self._reply(200, dict(r, available=True, path=rel.strip("/")))
        elif path == "/lists":
            self._reply(200, {{"lists": _list_playlists(), "dir": PLAYLIST_DIR}})
        elif path == "/thumb":
            qs = self._qs()
            with state_lock: cur = state["file"]
            f = (qs.get("file") or [cur])[0]
            # Sans `t` : la vignette de RÉFÉRENCE du média (stockée). Avec `t` : l'image à cet
            # instant, calculée à la demande (choix de la vignette, aperçu).
            if (qs.get("t") or [""])[0] == "":
                data = _poster(f)
            else:
                try: w = max(64, min(960, int((qs.get("w") or ["160"])[0])))
                except ValueError: w = 160
                pth = _resolve_path(f)
                data = _grab_jpeg(pth, float(qs["t"][0] or 0), w) if pth else None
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
        elif path == "/chase_live":
            # Rejoindre le direct d'un fichier en cours d'enregistrement : lecture à `behind` s
            # derrière ce qui est déjà écrit (défaut 3 s, plancher 1 s — en deçà le décodeur
            # attendrait la suite à chaque image).
            with state_lock:
                f = state["file"]
            g = _growing_info(_resolve_path(f)) if f else None
            if not g or not g["recording"]:
                self._reply(409, {{"ok": False, "error": "le fichier chargé n'est pas en cours d'enregistrement"}}); return
            behind = max(1.0, float(body.get("behind") or 3.0))
            with state_lock:
                state["seek"] = max(0.0, g["duration"] - behind)
                state["paused"] = False
            restart()
            self._reply(200, {{"ok": True, "seek": round(max(0.0, g["duration"] - behind), 2)}})
        elif path == "/media_info":
            # Fiches techniques d'un LOT de fichiers (chemins relatifs au volume). Borné : au-delà
            # de MAX, la réponse dit ce qui reste et la console redemande.
            MAX = 8
            want = [str(x) for x in (body.get("files") or []) if isinstance(x, str)]
            out, done = {{}}, 0
            for rel in want:
                full = os.path.realpath(os.path.join(MEDIA_ROOT, rel))
                if not full.startswith(os.path.realpath(MEDIA_ROOT) + os.sep):
                    continue
                inf = _info_cached(full)
                if inf is None and done < MAX:
                    inf = _media_info(full); done += 1
                if inf is not None:
                    out[rel] = inf
            self._reply(200, {{"info": out}})
        elif path == "/file" and (body.get("file") or "").strip().startswith(EXT_PREFIX):
            # Fichier du SERVEUR RÉSEAU : copie locale d'abord, chargement à la fin de la copie.
            cue_ext = bool(body.get("cue"))
            def _load(local_rel):
                _recent_add(local_rel)
                with state_lock:
                    state["file"] = local_rel; state["seek"] = 0.0; state["paused"] = False
                    state["cue"] = cue_ext
                    state["pl_index"] = -1; state["in_point"] = None; state["out_point"] = None
                restart()
            ok, err = _ext_fetch(body["file"].strip()[len(EXT_PREFIX):], _load)
            if not ok:
                self._reply(409, {{"ok": False, "error": err}}); return
            self._reply(200, {{"ok": True, "copying": _ext["state"] == "copie", "dst": _ext["dst"]}})
        elif path == "/file":
            _recent_add(body.get("file"))
            with state_lock:
                state["file"] = (body.get("file") or "").strip()
                state["seek"] = 0.0
                state["paused"] = False
                # `cue` : chargé calé sur sa 1re image, en pause (geste « charger » de la
                # bibliothèque) ; sans, le média part à l'antenne (comportement historique).
                state["cue"] = bool(body.get("cue"))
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
                state["_ant_frames"] = 0; _native_antenna_reset()
                if state["pl_index"] >= len(items):
                    state["pl_index"] = -1
            threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            self._reply(200, {{"ok": True, "playlist": items}})
        elif path == "/pl_add" and (body.get("file") or "").strip().startswith(EXT_PREFIX):
            # Fichier réseau : copié, PUIS ajouté (la playlist ne pointe que des fichiers locaux).
            def _add(local_rel):
                with state_lock:
                    state["playlist"].append(_pl_item(local_rel))
                threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            ok, err = _ext_fetch(body["file"].strip()[len(EXT_PREFIX):], _add)
            if not ok:
                self._reply(409, {{"ok": False, "error": err}}); return
            self._reply(200, {{"ok": True, "copying": _ext["state"] == "copie", "dst": _ext["dst"]}})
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
        elif path == "/soustitre":
            # Générateur de sous-titres OP-47 : mire de chaîne pour la recette du scope.
            with state_lock:
                st = state["soustitre"]
                if "actif" in body:
                    st["actif"] = bool(body["actif"])
                if "lignes" in body:
                    v = body["lignes"]
                    if isinstance(v, str):
                        v = [x for x in v.split("|")]
                    st["lignes"] = [str(x)[:40] for x in (v or [])][:4]
                if "texte" in body:              # forme courte : une seule ligne
                    st["lignes"] = [str(body["texte"])[:40]]
                for cle, bas, haut in (("magazine", 1, 8), ("page", 100, 899)):
                    if cle in body:
                        try:
                            st[cle] = max(bas, min(haut, int(body[cle])))
                        except (TypeError, ValueError):
                            return self._reply(400, {{"error": "%s invalide" % cle}})
                out = dict(st)
            self._reply(200, {{"ok": True, "soustitre": out}})
        elif path == "/antennatc":
            # Réglage du TC Antenne (flux ANC anc_1) : mode up|down, cible playlist_end|next_pause,
            # reset=True remet le compteur ascendant à zéro (début de playlist).
            with state_lock:
                if "mode" in body:
                    mm = str(body.get("mode") or "up")
                    state["antenna_tc"]["mode"] = mm if mm in ("up", "down") else "up"
                if "target" in body:
                    tg = str(body.get("target") or "playlist_end")
                    state["antenna_tc"]["target"] = tg if tg in ("playlist_end", "next_pause") else "playlist_end"
                if body.get("reset"):
                    state["_ant_frames"] = 0; _native_antenna_reset()
            self._reply(200, {{"ok": True, "antenna_tc": state["antenna_tc"]}})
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
        elif path == "/audio_route":
            # Routage des canaux source vers les A_CHANNELS sorties, À CHAUD (pas de reconstruction
            # du pipeline : c'est le feeder qui compose). Deux formes : {{route:[s1..s8]}} entier, ou
            # {{out, src}} pour un seul canal. Numéros 1-based ; 0 = silence. Un canal source absent
            # du clip courant sort en silence (et revient si le clip suivant le porte).
            with state_lock:
                au = state["audio"]
                if isinstance(body.get("monitor"), list) and len(body["monitor"]) == 2:
                    # Sortie monitoring : [canal gauche, canal droit], 1-based, 0 = silence.
                    try:
                        au["monitor"] = [max(0, int(x)) for x in body["monitor"]]
                    except (TypeError, ValueError):
                        return self._reply(400, {{"ok": False, "error": "monitor : deux entiers attendus"}})
                    if "route" not in body and "out" not in body:
                        mon = list(au["monitor"])
                        log("monitoring audio : %s" % ",".join(str(x) for x in mon), "info")
                        return self._reply(200, {{"ok": True, "monitor": mon}})
                if isinstance(body.get("route"), (list, str)):
                    au["route"] = _parse_route(body["route"])
                elif "out" in body:
                    try:
                        o = int(body.get("out")); src = int(body.get("src") or 0)
                    except (TypeError, ValueError):
                        return self._reply(400, {{"ok": False, "error": "out/src entiers attendus"}})
                    if not (1 <= o <= A_CHANNELS) or src < 0:
                        return self._reply(400, {{"ok": False, "error": "out ∈ 1..%d, src ≥ 0" % A_CHANNELS}})
                    au["route"][o - 1] = src
                else:
                    return self._reply(400, {{"ok": False, "error": "route ou out/src requis"}})
                route = list(au["route"])
            log("routage audio : %s" % ",".join(str(x) for x in route), "info")
            self._reply(200, {{"ok": True, "route": route}})
        elif path == "/log_level":
            # Verbosité À CHAUD (pas de redéploiement) : instruction d'incident. Le niveau
            # PERSISTANT reste le champ `log_level` du config_schema ; celui-ci est volatil.
            ok = set_log_level(body.get("level") or body.get("log_level"))
            self._reply(200 if ok else 400, {{"ok": ok, "log_level": LOG_LEVEL}})
        else:
            self._reply(404, {{"error": "not found"}})
    def log_message(self, *a): pass


try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
def _supervised(fn):
    """Relance un feeder qui lève : une exception NON rattrapée tuait le thread sans un mot, et la
    sortie se figeait (vidéo) ou se taisait (audio) alors que le conteneur restait « up ». Journal
    + relance après 1 s ; le compteur est publié sur :8080 pour qu'un redémarrage en boucle se
    voie."""
    def _run():
        while True:
            try:
                fn()
                log("%s s'est terminé — relance" % fn.__name__, "warning")
            except Exception:
                import traceback
                log("%s : exception — relance dans 1 s\n%s" % (fn.__name__, traceback.format_exc()), "error")
                with metrics_lock:
                    metrics.setdefault("feeder_restarts", {{}})
                    metrics["feeder_restarts"][fn.__name__] = metrics["feeder_restarts"].get(fn.__name__, 0) + 1
            time.sleep(1)
    threading.Thread(target=_run, name=fn.__name__, daemon=True).start()

if _GENLOCK_OFF_ASKED:
    log("config genlock=off ignorée : le mode non genlocké est retiré depuis 0.24.0", "warning")
_native_start()

if state["playlist"]:
    threading.Thread(target=_probe_playlist_durations, daemon=True).start()

if (state["file"] or "").strip():
    restart()

while True:
    time.sleep(1)
