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
# « p » / « i » (forme courte des préréglages) sont refusées par libmxl (« Invalid interlace_mode: p ») :
# l'écrivain échouait en boucle (stills, dell-1, 2026-10-20).
SCAN = str(CONFIG.get("scan") or "progressive")
SCAN = {{"p": "progressive", "i": "interlaced_tff"}}.get(SCAN, SCAN)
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

# ─── SORTIE KEY (0.41.15) : la couche ALPHA du clip, en flux vidéo à part ──────────────────────
# Un clip avec transparence (QuickTime Animation ARGB, ProRes 4444 avec alpha…) donne son fill sur
# <hostname> et son key sur <hostname>_key : Y = alpha pleine échelle, chroma neutre — le contrat du
# flux `_key` du plugin stills, celui que lit le keyer linéaire du mixer. L'élément écrit le key AU
# MÊME CRÉNEAU que son fill (bobiplayout ≥ 0.3.4, image média ≥ 0.28.2) : la paire est appariée
# par construction, sans groupe de lecture synchrone. Clip sans alpha → key OPAQUE ; noir → key
# TRANSPARENT. Désactivé par défaut (config `key_output`, redéploiement) : désactivé = aucun flux,
# et un flux laissé par un déploiement précédent est RETIRÉ du domaine au démarrage.
_ko = CONFIG.get("key_output", False)
KEY_OUT = _ko if isinstance(_ko, bool) else str(_ko).strip().lower() in ("1", "true", "yes", "on")
KEY_SHM = HOSTNAME + "_key"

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
ASSET_PREFIX = "asset:"


def _pl_item(x):
    """Normalise une entrée de playlist en objet enrichi. Accepte un chemin (str, rétrocompat),
    « asset:<id> », ou un dict {{file, asset, title, in, out, loop, pause}}.

    IDENTITÉ (0.39.0) : une entrée désigne le MÉDIA (`asset`, son identité dans la base des
    médias, la même que dans le sidecar .xml du fichier), et `file` n'est plus qu'un INDICE — le
    dernier chemin où on l'a vu sur ce nœud. Au chargement, c'est l'identité qui fait foi (cf.
    _entry_path) : la playlist survit au déplacement d'un fichier et à l'import du projet sur un
    autre serveur. Une entrée sans identité (fichier hors base, URL) reste un chemin."""
    def _num(v):
        if v in (None, ""): return None
        try: return max(0.0, float(v))
        except Exception: return None
    d = x if isinstance(x, dict) else {{"file": x}}
    f = str(d.get("file") or "").strip()
    aid = str(d.get("asset") or "").strip()
    if f.startswith(ASSET_PREFIX):
        aid, f = aid or f[len(ASSET_PREFIX):].strip(), ""
    return {{"file": f, "asset": aid or None,
             "title": (str(d.get("title")).strip()[:200] or None) if d.get("title") else None,
             "in": _num(d.get("in")), "out": _num(d.get("out")),
             "loop": _as_bool(d.get("loop")),
             "pause": _as_bool(d.get("pause"))}}

# ─── runtime state ───────────────────────────────────────────────────────────
state_lock = threading.Lock()
state = {{
    "file":       CONFIG.get("file") or "",
    "asset":      None,       # identité du média chargé (base des médias), None = hors base
    "title":      None,       # titre de sa fiche (fourni par la console), sinon le nom du fichier
    # Média glissé PENDANT la lecture hors playlist : il passe à l'antenne à la fin du clip
    # courant (le « suivant »), au lieu de couper l'antenne. Cf. /drop.
    "queued":     None,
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
    "pl_name":    "",         # playlist enregistrée / chargée en dernier ("" = nouvelle)
    "pl_id":      "",         # sa fiche dans la base des médias ("" = aucune : nouvelle, ou ancien fichier)
    "_pl_saved":  "[]",       # signature (_pl_sig) de la playlist à son dernier enregistrement / chargement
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

# Code du média et clé de VERSION (`clip__a1b2c3_h264.mp4`, règle de app/media_naming.py) : le
# libellé garde le nom, et dit la version entre parenthèses — « clip.mp4 (h264) ».
_CODE_RE = re.compile(r"__(?:[0-9a-f]{{8}}|[0-9a-f]{{6}})(?:(_[va]\d{{1,3}}|_proxy)|_([a-z][a-z0-9]{{0,15}}))?(\.[^./]{{1,8}})?$")


def _media_label(path):
    return _CODE_RE.sub(lambda m: (m.group(1) or "") + (m.group(3) or "") + (" (%s)" % m.group(2) if m.group(2) else ""), path)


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
                    # Libellé (options des macros) : sans le code du média (`<nom>__<code>.<ext>`,
                    # règle de app/media_naming.py) — la valeur, elle, reste le chemin réel.
                    e["label"] = _media_label(e["path"])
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
            items = [_pl_export(it) for it in state["playlist"]]
        # version 2 : les entrées portent l'identité du média (`asset`) ; `file` n'est qu'un indice.
        with open(os.path.join(PLAYLIST_DIR, fn), "w", encoding="utf-8") as f:
            json.dump({{"name": fn[:-5], "version": 2, "items": items}}, f, ensure_ascii=False, indent=1)
        with state_lock:
            state["pl_name"] = fn[:-5]; state["_pl_saved"] = _pl_sig(items); state["pl_id"] = ""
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
        items = _adopt_identity([_pl_item(x) for x in (raw or [])])
        items = [it for it in items if it["file"] or it["asset"]]
        with state_lock:
            state["playlist"] = items
            state["pl_index"] = -1
            state["pl_name"] = fn[:-5]; state["_pl_saved"] = _pl_sig(items); state["pl_id"] = ""
            state["_ant_frames"] = 0; _native_antenna_reset()
        threading.Thread(target=_probe_playlist_durations, daemon=True).start()
        return items, None
    except Exception as e:
        return None, str(e)


# ─── IDENTITÉ DES MÉDIAS : identité → copie sur CE nœud (0.39.0) ─────────────────────────────
# Chaque fichier de la base porte son identité dans son sidecar (<fichier>.xml, `<media id="…">`,
# posé par l'analyse du nœud — cf. script_templates/media_scan.py). Le player la lit LUI-MÊME sur
# son volume : aucun appel à l'orchestrateur (il n'en a pas les droits), et une playlist par
# identité tient hors ligne, après un déplacement de fichier ou l'import du projet ailleurs.
# Index identité → chemin : construit en parcourant le volume, HORS des requêtes HTTP (le serveur
# de contrôle n'a qu'un fil) — par _asset_watch, qui ne repasse que si une entrée manque ou si un
# chemin connu a disparu. Une copie absente se RAPATRIE par la console (/api/media/fetch, copie
# vérifiée) : le conteneur n'a pas d'accès à l'orchestrateur.
#
# Le repli « copie ext » (copie par le player d'un fichier de partage réseau, avant 0.39.0) est
# RETIRÉ : un fichier réseau s'importe dans la base (/api/media/import_share), puis se charge
# comme n'importe quel média.
_SIDE_ID_RE = re.compile(r'<media\b[^>]*?\bid="([^"]+)"')
_SIDE_VER_RE = re.compile(r'<media\b[^>]*?\bversion="([^"]+)"')
_ASSET_RESCAN_S = 5.0
_asset_lock = threading.Lock()
# map : {{identité: {{"versions": {{clé: chemin}}, "best": clé}}}} ; rev : {{chemin: clé de version}}.
_asset_idx = {{"map": {{}}, "rev": {{}}, "t": 0.0, "dirty": True}}
_fmt_cache = {{}}          # (chemin, mtime, taille) → format sondé (choix de version)


def _sidecar_id(full):
    """Identité écrite dans le sidecar d'un fichier média, ou None."""
    try:
        with open(full + ".xml", "r", encoding="utf-8", errors="replace") as f:
            m = _SIDE_ID_RE.search(f.read(1 << 16))
        return m.group(1) if m else None
    except OSError:
        return None


def _sidecar_info(full):
    """(identité, clé de version) écrites dans le sidecar ; version absente = l'original."""
    try:
        with open(full + ".xml", "r", encoding="utf-8", errors="replace") as f:
            head = f.read(1 << 16)
    except OSError:
        return None, None
    m = _SIDE_ID_RE.search(head)
    if not m:
        return None, None
    v = _SIDE_VER_RE.search(head)
    return m.group(1), (v.group(1) if v else "original")


def _fmt_of(rel):
    """Format sondé d'une copie (mémorisé tant que le fichier ne change pas)."""
    full = os.path.join(MEDIA_ROOT, rel)
    try:
        st = os.stat(full)
    except OSError:
        return None
    k = (rel, st.st_mtime, st.st_size)
    if k not in _fmt_cache:
        _fmt_cache[k] = _probe(full)
    return _fmt_cache[k]


def _fmt_matches(f):
    """Ce format est-il CELUI de la sortie (taille, cadence d'images, balayage) ?"""
    if not f or not f.get("width"):
        return False
    rate = FPS_NUM / float(FPS_DEN)
    return (f["width"], f["height"]) == (WIDTH, HEIGHT) and abs((f.get("fps") or 0) - rate) < 0.01 \
        and bool(f.get("interlaced")) == INTERLACED


def _best_version(vers):
    """★ CHOIX AUTOMATIQUE DE LA VERSION (0.41.8). Le player lisait la PREMIÈRE copie portant
    l'identité, dans l'ordre alphabétique du volume : l'original ou n'importe quelle version, au
    hasard des noms. Règle : la version AU FORMAT DE LA SORTIE si elle existe (l'original d'abord
    s'il l'est), sinon l'original, sinon la première trouvée."""
    if len(vers) == 1:
        return next(iter(vers))
    order = (["original"] if "original" in vers else []) + sorted(k for k in vers if k != "original")
    for k in order:
        if _fmt_matches(_fmt_of(vers[k])):
            return k
    return order[0]


def _asset_scan():
    """Index des médias du volume qui portent une identité : leurs copies PAR VERSION et la version
    à lire (cf. _best_version)."""
    out = {{}}
    for root, dirs, files in os.walk(MEDIA_ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        names = set(files)
        for fn in sorted(files):
            if not fn.endswith(".xml"):
                continue
            media = fn[:-4]
            if media not in names or not media.lower().endswith(MEDIA_EXTS):
                continue
            aid, ver = _sidecar_info(os.path.join(root, media))
            if aid:
                vers = out.setdefault(aid, {{"versions": {{}}}})["versions"]
                vers.setdefault(ver, os.path.relpath(os.path.join(root, media), MEDIA_ROOT))
    rev = {{}}
    for aid, e in out.items():
        e["best"] = _best_version(e["versions"])
        for k, rel in e["versions"].items():
            rev[rel] = k
    return out, rev


def _asset_refresh():
    m, rev = _asset_scan()
    with _asset_lock:
        _asset_idx.update(map=m, rev=rev, t=time.time(), dirty=False)
    return m


def _version_of_path(rel):
    """Clé de version de la copie `rel` ("original" si elle n'en porte pas), None si inconnue."""
    with _asset_lock:
        return _asset_idx["rev"].get(rel)


def _asset_find(aid, version=None):
    """Chemin (relatif au volume) de la copie de `aid` présente ici, ou None : la version demandée,
    sinon celle au format de la sortie (cf. _best_version). Ne parcourt JAMAIS le volume (appelé
    depuis les requêtes) : un chemin connu qui a disparu marque l'index à refaire, et _asset_watch
    le refait dans la seconde."""
    if not aid:
        return None
    with _asset_lock:
        e = _asset_idx["map"].get(aid)
    if e is None:
        return None
    rel = e["versions"].get(version) if version else None
    if rel is None:
        rel = e["versions"].get(e["best"])
    if rel is None:
        return None
    # Un stat seulement (appelé à chaque /state, pour chaque entrée) : un AUTRE média posé au même
    # chemin est rattrapé par la réindexation périodique, pas ici.
    if os.path.isfile(os.path.join(MEDIA_ROOT, rel)):
        return rel
    with _asset_lock:
        _asset_idx["dirty"] = True
    return None


def _entry_path(it):
    """Chemin à charger pour une entrée de playlist : la copie de son média s'il en a une identité
    (l'indice `file` est mis à jour au passage), sinon son chemin. "" = média absent de ce nœud."""
    aid = it.get("asset")
    if not aid:
        return it.get("file") or ""
    rel = _asset_find(aid, it.get("version"))
    if rel:
        it["file"] = rel
        return rel
    return ""


def _entry_path_now(it):
    """`_entry_path` pour un GESTE de l'utilisateur (charger, glisser, mettre en suivant) : un média
    absent de l'index est cherché sur le volume AVANT de répondre « sans copie ». L'index n'était
    refait que pour les entrées de la playlist : un fichier arrivé après le démarrage (envoi depuis
    le poste, copie, enregistrement) restait introuvable — recette du 2026-10-12. Borné : au plus
    une relecture du volume toutes les 2 s (pas sur /state, appelé en boucle)."""
    f = _entry_path(it)
    if f or not it.get("asset"):
        return f
    with _asset_lock:
        recent = time.time() - _asset_idx["t"] < 2.0
    if not recent:
        try:
            _asset_refresh()
        except Exception as e:                                       # noqa: BLE001
            log("index des médias : %s" % e, "warning")
        f = _entry_path(it)
    return f


def _rescan_asked(body):
    """`rescan` (0.41.34): the console just copied here the version at the output's format, while
    another version was already here — the index still pointed at that one and the player read it
    (640×360 converted on the fly, 2026-12-06). Re-read the volume before resolving the media."""
    if not body.get("rescan"):
        return
    try:
        _asset_refresh()
    except Exception as e:                                       # noqa: BLE001
        log("index des médias : %s" % e, "warning")


def _entry_avail(it):
    """« here » (lisible ici) | « missing » (pas de copie sur ce nœud : à rapatrier)."""
    f = it.get("file") or ""
    if not it.get("asset") and (f.startswith(("http://", "https://")) or not f):
        return "here"
    p = _entry_path(it)
    return "here" if p and os.path.exists(_resolve_path(p)) else "missing"


def _adopt_identity(items):
    """Reprise douce des playlists par CHEMIN : un fichier dont le sidecar porte une identité
    devient cette identité (le chemin reste en indice) ; un chemin inconnu reste un chemin."""
    for it in items:
        f = it.get("file") or ""
        if it.get("asset") or not f or f.startswith(("http://", "https://")):
            continue
        aid = _sidecar_id(_resolve_path(f))
        if aid:
            it["asset"] = aid
    return items


def _pl_export(it):
    """Entrée telle qu'on l'enregistre (fichier .json, déploiement)."""
    return {{"asset": it.get("asset"), "file": it.get("file") or "", "title": it.get("title"),
             "in": it.get("in"), "out": it.get("out"),
             "loop": bool(it.get("loop")), "pause": bool(it.get("pause"))}}


def _pl_sig(items):
    """Ce qu'une playlist DIT (média, points, options), pour savoir si elle a changé depuis son
    enregistrement. Pas le chemin : l'identité peut le déplacer sans que personne n'y ait touché."""
    return json.dumps([[it.get("asset") or it.get("file") or "", it.get("in"), it.get("out"),
                        bool(it.get("loop")), bool(it.get("pause"))] for it in items])


def _pl_move(indices, to=None, position=None):
    """Déplace les entrées `indices` (en bloc, dans leur ordre) : AVANT l'entrée `to` de la liste
    d'origine (glisser ; len = à la fin), ou de sorte que la première arrive à `position` (macro).
    L'entrée à l'antenne reste la même — pl_index la SUIT (/playlist, lui, garde le numéro). Le
    suivant préparé se recalcule de lui-même (signature de _predict_next). Sous state_lock."""
    pl = state["playlist"]; n = len(pl)
    sel = sorted(set(i for i in indices if 0 <= i < n))
    if not sel:
        return False
    cur = pl[state["pl_index"]] if 0 <= state["pl_index"] < n else None
    rest = [it for i, it in enumerate(pl) if i not in sel]
    if position is not None:
        at = max(0, min(len(rest), int(position)))
    else:
        t = max(0, min(n, int(to)))
        at = t - sum(1 for i in sel if i < t)
    state["playlist"] = rest[:at] + [pl[i] for i in sel] + rest[at:]
    if cur is not None:
        state["pl_index"] = next(i for i, it in enumerate(state["playlist"]) if it is cur)
    return True


def _asset_watch():
    """Index identité → chemin tenu à jour : au démarrage, puis seulement quand il le faut (chemin
    connu disparu, ou une entrée de la playlist / le suivant sans copie ici, toutes les 5 s)."""
    while True:
        with _asset_lock:
            dirty, age = _asset_idx["dirty"], time.time() - _asset_idx["t"]
        want = False
        if not dirty and age >= _ASSET_RESCAN_S:
            with state_lock:
                ents = list(state["playlist"]) + ([state["queued"]] if state.get("queued") else [])
            want = any(e.get("asset") and _asset_find(e["asset"]) is None for e in ents)
        if dirty or want:
            try:
                _asset_refresh()
            except Exception as e:                                   # noqa: BLE001
                log("index des médias : %s" % e, "warning")
        time.sleep(1.0)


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
# NOT the bus write size: this is the read unit of the Avid MXF audio FILES (bobigrowsrc units mode,
# 20 ms ~ one video frame of PCM). The core setting mxl_audio_grain_us (bobimxl.audio_grain) does not
# apply: the bus audio is written by the native bobiplayout element, not by this script.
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
             "stream=width,height,r_frame_rate,field_order", "-show_entries", "format=duration",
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
        il = str(st.get("field_order") or "").lower() in ("tt", "bb", "tb", "bt")
        return {{"width": w, "height": h, "fps": round(fps, 3), "interlaced": il, "duration": dur}}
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
        paths = [_resolve_path(p) for p in (_entry_path(it) for it in state["playlist"]) if p]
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


def _pl_next_playable(pl, idx, loop):
    """(index, chemin) de l'entrée qui suit `idx` — en SAUTANT celles dont le média n'a pas de
    copie sur ce nœud (un trou d'antenne vaut moins que le clip suivant) ; (None, "") en fin de
    playlist. Sous state_lock. Commune à _handle_eof et _predict_next, qui doivent rester miroirs."""
    n = len(pl)
    for k in range(1, n + 1):
        j = idx + k
        if j >= n:
            if not loop:
                return None, ""
            j %= n
        p = _entry_path(pl[j])
        if p:
            return j, p
    return None, ""


def _entry_updates(it, path, idx):
    """Champs d'état qui mettent l'entrée `it` (chemin résolu `path`) à l'antenne."""
    return {{"pl_index": idx, "file": path, "asset": it.get("asset"), "title": it.get("title"),
             "in_point": it.get("in"), "out_point": it.get("out"),
             "seek": it.get("in") or 0.0, "paused": False}}


def _queued_locked():
    """(entrée, chemin) du SUIVANT glissé hors playlist, ou (None, "") — sous state_lock. Un suivant
    dont la copie a disparu est abandonné (et dit), plutôt que de couper l'antenne sur un trou."""
    q = state.get("queued") if state["pl_index"] < 0 else None
    if not q:
        return None, ""
    qp = _entry_path(q)
    return (q, qp) if qp else (None, "")


def _handle_eof(gen):
    """Décide l'action de fin de média (appelé une seule fois par génération depuis le feeder)."""
    action = None
    with state_lock:
        if state["gen"] != gen or state["_eof_gen"] == gen:
            return
        state["_eof_gen"] = gen
        pl = state["playlist"]; idx = state["pl_index"]
        cur_item = pl[idx] if (0 <= idx < len(pl)) else None
        q, qp = _queued_locked()
        if state.get("queued") and q is None and idx < 0:
            log("suivant abandonné : %s n'a plus de copie sur ce nœud" % (
                state["queued"].get("title") or state["queued"].get("asset") or state["queued"].get("file")), "warning")
            state["queued"] = None
        if cur_item and cur_item.get("loop"):
            # loop par clip : reboucle ce clip (sur son point In) au lieu d'enchaîner.
            state["seek"] = cur_item.get("in") or 0.0
            state["paused"] = False
            action = "rewind"
        elif q is not None:
            # Média glissé pendant la lecture : il prend l'antenne à la fin du clip courant.
            state.update(_entry_updates(q, qp, -1)); state["queued"] = None
            action = "restart"
        elif idx >= 0 and state["pl_auto"] and pl and cur_item and cur_item.get("pause"):
            # Pause fin de clip : freeze sur la dernière image sans avancer
            state["paused"] = True
            action = "freeze"
        elif idx >= 0 and state["pl_auto"] and pl:
            nxt, nf = _pl_next_playable(pl, idx, state["pl_loop"])
            if nxt is not None and nxt != (idx + 1) % len(pl):
                log("playlist : entrée(s) sans copie sur ce nœud sautée(s) avant la n° %d" % (nxt + 1), "warning")
            if nxt is not None:
                state.update(_entry_updates(pl[nxt], nf, nxt))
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
    """Formats acceptés en sortie de tête. Sortie KEY : les mêmes formats AVEC alpha (A420/A422/A444,
    8 et 10/12 bits) sont ajoutés APRÈS : videoconvert garde un format sans alpha pour un clip qui
    n'en a pas (aucun plan de plus à convertir), et choisit le format avec alpha pour un clip qui en
    a un (perdre l'alpha le pénalise) — mesuré au banc le 2026-10-28 dans cet ordre."""
    fmts = [_GST_VFMT]
    if _BPS == 1 and _PLAYOUT_NARROWS:
        fmts += {{"420": ["I420_10LE", "I420_12LE"], "422": ["I422_10LE", "I422_12LE"],
                  "444": ["Y444_10LE", "Y444_12LE"]}}.get(CHROMA, [])
    if _key_on():
        a8 = {{"420": "A420", "422": "A422", "444": "A444"}}.get(CHROMA)
        if a8:
            deep = [a8 + "_10LE", a8 + "_12LE"]
            if _BPS == 2:              # flux 10/12 bits : la profondeur du flux seulement (aucune réduction)
                fmts += [a8 + ("_12LE" if BIT_DEPTH >= 12 else "_10LE")]
            else:
                fmts += [a8] + (deep if _PLAYOUT_NARROWS else [])
    return fmts[0] if len(fmts) == 1 else "{{ %s }}" % ", ".join(fmts)


def _key_on():
    """Sortie key demandée ET possible : l'élément sait l'écrire (propriété `key-flow-def`)."""
    return KEY_OUT and _KEY_CAPABLE


def _key_capable():
    try:
        f = Gst.ElementFactory.find("bobiplayout")
        el = f.create(None) if f else None
        return bool(el) and el.find_property("key-flow-def") is not None
    except Exception:
        return False


def _playout_narrows():
    """L'élément bobiplayout réduit-il le 10/12 bits lui-même ? (version du plugin ≥ 0.2.0)"""
    try:
        p = Gst.Registry.get().find_plugin("bobimxl")
        v = tuple(int(x) for x in (p.get_version() if p else "0").split(".")[:3])
        return v >= (0, 2, 0)
    except Exception:
        return False


_PLAYOUT_NARROWS = _playout_narrows()
_KEY_CAPABLE = _key_capable()
if KEY_OUT and not _KEY_CAPABLE:
    log("ERREUR : sortie key demandée, mais l'élément bobiplayout de l'image ne sait pas l'écrire — "
        "il faut l'image média ≥ 0.28.2 (bobiplayout ≥ 0.3.4). Aucun flux %s." % KEY_SHM, "error")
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


def _key_flow_remove():
    """Sortie key désactivée = flux NON présent : celui d'un déploiement précédent (key activé) est
    retiré, sinon l'aval lirait un key figé. Le répertoire du flux seulement, jamais de ramasse-miettes
    global (il détruit les flux d'autres processus)."""
    import shutil
    try:
        shutil.rmtree(os.path.join(bobimxl.DEFAULT_DOMAIN, bobimxl.flow_id(KEY_SHM) + ".mxl-flow"))
        log("sortie key désactivée : flux %s retiré du domaine" % KEY_SHM, "info")
    except FileNotFoundError:
        pass
    except Exception as e:                                            # noqa: BLE001
        log("sortie key : flux %s non retiré (%s)" % (KEY_SHM, e), "warning")


RT_PRIORITY = bobimxl.rt_priority(CONFIG) if hasattr(bobimxl, "rt_promote") else 0
_GRID_COMM = "bobiplayout-gri"                 # thread name "bobiplayout-grille", cut to 15 by the kernel


def _grid_rt_state():
    """rt_priority / rt_priority_error as OBTAINED by the element's grid thread, read in /proc."""
    if not hasattr(bobimxl, "rt_promote"):
        return dict(rt_priority=0, rt_priority_error="orchestrator too old: no bobimxl.rt_promote")
    err = bobimxl.rt_state()["rt_priority_error"]
    try:
        for tid in os.listdir("/proc/self/task"):
            with open("/proc/self/task/%s/comm" % tid) as f:
                if f.read().strip() != _GRID_COMM:
                    continue
            t = int(tid)
            fifo = os.sched_getscheduler(t) == os.SCHED_FIFO
            return dict(rt_priority=os.sched_getparam(t).sched_priority if fifo else 0, rt_priority_error=err)
    except (OSError, ValueError) as e:
        return dict(rt_priority=0, rt_priority_error=err or str(e))
    return dict(rt_priority=0, rt_priority_error=err or "grid thread not found")


def _rt_keep_only_grid():
    """Every thread of this process in SCHED_FIFO, except the element's grid, back to SCHED_OTHER."""
    for tid in os.listdir("/proc/self/task"):
        try:
            t = int(tid)
            with open("/proc/self/task/%s/comm" % tid) as f:
                if f.read().strip() == _GRID_COMM:
                    continue
            if os.sched_getscheduler(t) == os.SCHED_FIFO:
                os.sched_setscheduler(t, os.SCHED_OTHER, os.sched_param(0))
        except FileNotFoundError:
            continue                                        # thread gone meanwhile
        except (OSError, ValueError) as e:
            log("player: thread %s not dropped back to normal priority (%s)" % (tid, e), "warning")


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
    if _key_on():
        # Même géométrie que le fill (l'élément le vérifie et refuse sinon).
        po.set_property("key-flow-def", bobimxl.build_flow_def(
            KEY_SHM, WIDTH, HEIGHT, CHROMA, BIT_DEPTH, FPS_NUM, FPS_DEN, interlace=SCAN, **_SLICE_KW))
    else:
        _key_flow_remove()
    po.set_property("anc1-flow-def", bobimxl.build_data_flow_def(ANC0_SHM, FPS_NUM, FPS_DEN))
    po.set_property("anc2-flow-def", bobimxl.build_data_flow_def(ANC1_SHM, FPS_NUM, FPS_DEN))
    opts = bobimxl._flow_options()
    if opts:
        po.set_property("writer-options", opts.decode() if isinstance(opts, bytes) else str(opts))
    po.set_property("queue-frames", _native_queue_frames())
    pipe.add(po)
    pipe.get_bus().set_sync_handler(_native_stream_status)
    # REAL-TIME PRIORITY (0.41.31, helpers dropped 0.41.32): the element spawns its grid thread (Rust, `bobiplayout-grille`)
    # inside READY→PAUSED, on the thread calling set_state, and a thread inherits its creator's
    # policy. So this thread is promoted for the state change only, then dropped back: the grid stays
    # in SCHED_FIFO, nothing else does (the pipeline holds no deck yet, decks are added later by
    # normal threads). The same state change also starts a helper of the element (measured on #1289,
    # 2026-11-23: one thread asleep in epoll_wait, created at NULL→READY): every FIFO thread but the
    # grid is dropped back too (_rt_keep_only_grid). What is published is read on the grid thread.
    _rt = hasattr(bobimxl, "rt_promote")
    if _rt:
        bobimxl.rt_promote(RT_PRIORITY)
    try:
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            log("moteur natif : le pipeline refuse de démarrer", "error")
    finally:
        if _rt:
            bobimxl.rt_release()
            _rt_keep_only_grid()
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
                if hasattr(bobimxl, "rt_release"):
                    bobimxl.rt_release()               # never FIFO, whoever started it (cf. _native_start)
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
        d = _dur_cached(_resolve_path(_entry_path(it)))
        rem += max(0.0, (it.get("out") or d) - (it.get("in") or 0.0))
        if target == "next_pause" and it.get("pause"):
            break
    return rem


def _native_restart():
    """Pendant natif de restart() : nouvelle tête à la position demandée, mise à l'antenne. La
    sortie ne s'interrompt pas : l'élément tient la dernière image jusqu'à la 1re trame neuve."""
    if _sync["on"]:
        # Un rechargement ordinaire pendant une lecture synchrone : reprise en main du player.
        _sync_leave("restart")
    with state_lock:
        f, seek, speed = state["file"], state["seek"], state["speed"]
        ip, op, idx = state["in_point"], state["out_point"], state["pl_index"]
        cue = bool(state.get("cue"))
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
    if cue:
        # CHARGER SANS LIRE (28/10, rapporté par l'utilisateur : « il se met en lecture un court
        # instant avant de s'arrêter »). L'image en cours est FIGÉE tout de suite — en pause,
        # l'élément ne montre aucune image neuve, même d'une autre tête — et le cue n'est armé
        # qu'au moment de basculer (cf. _native_restart_body). Avant, la nouvelle tête prenait
        # l'antenne en lecture et le cue n'arrivait qu'au tour suivant du fil de synchronisation.
        po.set_property("paused", True)
    try:
        # La tête PRÉPARÉE (boucle, clip suivant) ne servira plus : retirée AVANT de créer la
        # nouvelle, sinon trois têtes coexistaient le temps du chargement — en UHD, au-delà des
        # 2 Go du conteneur (player tué par le noyau au changement de fichier, mesuré le
        # 2026-10-11). DANS la garde ci-dessus : ce retrait peut durer, et hors d'elle le cue d'un
        # pas à pas s'appliquait à l'ancienne tête (+1 image au lieu de +10, vu au banc).
        if armed:
            _native_remove_deck(armed["name"])
        _native_restart_body(f, seek, speed, ip, op, idx, gen, po, path, uri, cue)
    finally:
        _nat["restarting"] -= 1


def _native_restart_body(f, seek, speed, ip, op, idx, gen, po, path, uri, cue=False):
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
    if cue:
        # Ordre VOULU : cue armé pendant la pause (sans effet tant que rien n'est montré), puis la
        # bascule, puis la levée de pause → la 1re image neuve est celle de la nouvelle tête, et
        # l'élément se fige dessus. Le fil de synchronisation est prévenu : ne pas ré-armer.
        po.set_property("cue", True)
        po.set_property("active-deck", name)
        po.set_property("paused", False)
        _nat["cue_sent"] = gen
    else:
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
            return (state["file"], cur.get("in"), cur.get("out"), idx, {{"seek": cur.get("in") or 0.0, "paused": False}})
        q, qp = _queued_locked()
        if q is not None:
            return (qp, q.get("in"), q.get("out"), -1, dict(_entry_updates(q, qp, -1), queued=None))
        if idx >= 0 and state["pl_auto"] and pl and cur and cur.get("pause"):
            return None
        if idx >= 0 and state["pl_auto"] and pl:
            nxt, nf = _pl_next_playable(pl, idx, state["pl_loop"])
            if nxt is not None:
                it = pl[nxt]
                return (nf, it.get("in"), it.get("out"), nxt, _entry_updates(it, nf, nxt))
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
        q = state.get("queued") or {{}}
        return (state["file"], state["pl_index"], tuple((i.get("file"), i.get("asset"), i.get("in"), i.get("out"),
                i.get("loop"), i.get("pause")) for i in pl), state["pl_auto"], state["pl_loop"],
                (q.get("asset"), q.get("file"), q.get("in"), q.get("out")),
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


# DEADLINE WITNESS (P1, 2026-11-23): the common block read by the orchestrator. The deadline
# loop is the grid thread of the Rust element, out of Python's reach: no done() is possible, so
# only skipped grid slots count (delta of `slots-missed`); cycles stay 0 and late_* None.
_DW = (bobimxl.DeadlineWitness(FPS_DEN / FPS_NUM) if hasattr(bobimxl, "DeadlineWitness") else None)
_dw_last = [None, 0]          # element the counter belongs to, its last value (reset per element)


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
            empty = not state["file"]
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
        sync_on = _sync["on"]
        if not sync_on:
            # Player vidé (« Nouvelle playlist ») : noir, pas la dernière image du média retiré.
            _set("hold-black", bool((ea == "black" and eof) or empty))
        if _nat["restarting"] or sync_on:
            # Mode synchrone : pause, cue, noir et vitesse viennent des commandes DATÉES.
            sent.pop("paused", None); sent.pop("_cue", None); sent.pop("hold-black", None)
        elif cue:
            if not sent.get("_cue") and _nat.pop("cue_sent", None) == engine["gen"]:
                # Déjà armé à la bascule (_native_restart_body) : le ré-armer montrerait une
                # image de plus.
                sent["paused"] = False; sent["_cue"] = True
            elif not sent.get("_cue"):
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
            metrics["element_fps"] = round(po.get_property("fps"), 1)
            if not _bus["ok"]:                        # témoin du bus indisponible : repli sur l'élément
                metrics["fps"] = metrics["element_fps"]
            metrics["fresh_fps"] = round(po.get_property("fresh-fps"), 1)
            metrics["slots_missed"] = po.get_property("slots-missed")
            if _DW is not None:
                _sm = metrics["slots_missed"]
                if _dw_last[0] is not po or _sm < _dw_last[1]:
                    _dw_last[0] = po; _dw_last[1] = 0   # new element: its counter restarts at 0
                _DW.skipped(_sm - _dw_last[1]); _dw_last[1] = _sm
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
        if sync_on:
            # Bascules DATÉES : l'état du player suit la tête à l'antenne ; on ne garde que les
            # têtes de la lecture synchrone (le contrôleur retire les autres par /sync/drop).
            if act != _nat["active"]:
                _nat["active"] = act
                with metrics_lock:
                    metrics["eof"] = False
                    metrics["has_video"] = _nat["decks"].get(act, {{}}).get("video", False)
            with _sync["lock"]:
                gone = [n for n in _sync["dead"] if n != act]
                _sync["dead"] -= set(gone)
            for n in gone:
                if n in _nat["decks"] and n not in _sync["retiring"]:
                    _sync["retiring"].add(n)
                    threading.Thread(target=_sync_retire, args=(n,), daemon=True).start()
            continue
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


# ─── LECTURE SYNCHRONE (groupe de players, app/sync_groups.py ; docs/reference/SYNC_PLAY.md) ────
# Plusieurs players lisent ENSEMBLE : même image au même créneau de grille, audio compris. Le
# contrôleur choisit un instant de grille commun dans le futur et envoie à chaque player la MÊME
# ancre de présentation (instant TAI, temps média, vitesse) ; l'élément l'applique au créneau dit,
# et une commande arrivée en retard RATTRAPE sur la grille au lieu de glisser (propriété `schedule`
# de bobiplayout, image média ≥ 0.28). Ici on ne fait que :
#   · préparer des têtes à l'avance (/sync/prepare : décodeur ouvert, file pleine, rien à l'antenne) ;
#   · relayer les commandes datées (/sync/at) après avoir vérifié l'instant contre NOTRE horloge
#     (CLOCK_TAI, celle de libmxl) — un instant hors fenêtre est REFUSÉ et dit pourquoi ;
#   · publier le témoin de l'élément (/sync) : index de grille, image écrite, retard en images.
# En mode synchrone, le player ne décide plus rien : ni armement de la suite, ni action de fin
# (une tête finie TIENT sa dernière image), ni pause / cue / noir recopiés de son état. Toute
# commande de transport ordinaire (console, macro du player) le fait SORTIR du mode — reprise en
# main explicite, que le contrôleur constate (`left`) et signale.
# `dead` : têtes à retirer dès qu'elles ne sont plus à l'antenne (celles d'avant le mode synchrone,
# les têtes oubliées par /sync/drop, celle qu'une nouvelle préparation de la même clé remplace).
# Jamais « toute tête inconnue » : une tête en cours d'ouverture n'a pas encore de nom connu ici.
_sync = {{"on": False, "group": None, "since": 0.0, "left": None, "decks": {{}}, "lock": threading.Lock(),
         "retiring": set(), "dead": set()}}
SYNC_MAX_AHEAD_S = 60.0     # un instant plus lointain trahit une horloge en désaccord, pas une commande
SYNC_MAX_LATE_S = 5.0       # plus ancien : refusé (le rattrapage viderait la tête au lieu de la lire)
SYNC_MAX_DECKS = 3          # têtes gardées en mode synchrone : courante, ligne suivante, recherche
# Gestes de transport qui reprennent le player en main (sortie du mode synchrone).
_SYNC_TAKEOVER = {{"/play", "/pause", "/loop", "/seek", "/chase_live", "/file", "/drop", "/cue", "/speed", "/step",
                  "/in", "/out", "/clearmarks", "/rangeloop", "/plgoto", "/plnext", "/plprev", "/loadlist"}}


def _tai_ns():
    """CLOCK_TAI : l'horloge que libmxl lit pour la grille (Clock::TAI). Jamais CLOCK_REALTIME —
    sur un nœud 2110 elle porte du TAI, ailleurs de l'UTC : 37 s d'écart selon le nœud."""
    return time.clock_gettime_ns(time.CLOCK_TAI)


def _sync_capable():
    po = _nat.get("po")
    return po is not None and po.find_property("schedule") is not None


def _sync_retire(name):
    try:
        _native_remove_deck(name)
    finally:
        _sync["retiring"].discard(name)


def _sync_enter(group):
    with _sync["lock"]:
        first = not _sync["on"]
        _sync.update(on=True, group=group, left=None)
        if first:
            _sync["since"] = time.time()
    if first:
        log("synchronous mode: entering (group %s)" % group, "info")
        _nat["armed"] = None
        _nat["sig"] = None
        _nat["po"].set_property("next-deck", "")
        with _sync["lock"]:
            _sync["dead"] |= set(_nat["decks"])


def _sync_leave(reason):
    """Sortie du mode synchrone : l'élément oublie les commandes datées ; l'état du player reprend
    le clip à l'antenne pour que la console et le prochain geste partent de ce qui est MONTRÉ."""
    act = _nat["po"].get_property("active-deck") if _nat.get("po") else ""
    with _sync["lock"]:
        if not _sync["on"]:
            return False
        cur = next((d for d in _sync["decks"].values() if d.get("name") and d["name"] == act), None)
        _sync.update(on=False, group=None, left={{"reason": reason, "at": time.time()}})
        _sync["decks"] = {{}}
        _sync["dead"] = set()
    _nat["po"].set_property("sync-release", True)
    for n in list(_nat["decks"]):
        if n != act:
            threading.Thread(target=_native_remove_deck, args=(n,), daemon=True).start()
    with metrics_lock:
        pos = float(metrics.get("position") or 0.0)
    if cur:
        with state_lock:
            state.update(file=cur["file"], asset=cur.get("asset"), title=cur.get("title"), seek=pos,
                         paused=True, cue=False, pl_index=-1, in_point=cur.get("in") or None,
                         out_point=cur.get("out"), speed=1.0)
        _nat["active"] = act
    log("synchronous mode: left (%s)" % reason, "info")
    return True


def _sync_prepare_job(key, rec):
    """Ouvre la tête (bloquant, jusqu'à 8 s) puis attend sa 1re trame en file : « prête »."""
    try:
        path = _resolve_path(rec["file"])
        uri = _to_uri(path)
        if not uri:
            raise RuntimeError("no playable uri")
        ip, op = rec.get("in") or 0.0, rec.get("out")
        stop_s = op if (op is not None and op > ip) else None
        name = _native_add_deck(uri, float(ip), 1.0, stop_s)
        if name is None:
            raise RuntimeError("deck did not open within 8 s")
        tcf = _native_deck_meta(name, path, ip, op, -1)
        with _sync["lock"]:
            live = _sync["decks"].get(key) is rec
            if live:
                rec.update(name=name, tc=tcf)
        if not live:                                  # oubliée pendant l'ouverture
            _native_remove_deck(name)
            return
        t_end = time.time() + 10.0
        dk = {{}}
        while time.time() < t_end:
            dk = (_sync_state().get("decks") or {{}}).get(name) or {{}}
            if dk.get("frames", 0) > 0 or dk.get("eos"):
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("no decoded frame within 10 s")
        d = _dur_cached(path)
        end = op if op else d
        with _sync["lock"]:
            rec.update(state="ready", duration=(round(max(0.0, end - ip), 4) if end else None),
                       file_duration=d, first_pts=dk.get("first_pts"))
        log("sync deck %s ready: %s (in %s, out %s, %s frames queued)" % (
            name, os.path.basename(path), ip, op, dk.get("frames")), "debug")
        # FILE PLEINE et vitesse de décodage LIBRE (la tête n'est pas à l'antenne : seule la contre-pression
        # de sa file l'arrête). Une paire fill / key n'est lancée que sur deux files pleines, et refusée si
        # un des deux fichiers se décode moins vite que la cadence (il répéterait des images à l'antenne).
        qmax = _native_queue_frames()
        t0, f0 = time.monotonic(), int(dk.get("frames") or 0)
        t_end = time.monotonic() + 6.0
        full, fps_dec = False, None
        while time.monotonic() < t_end:
            dk = (_sync_state().get("decks") or {{}}).get(name) or {{}}
            n = int(dk.get("frames") or 0)
            if n >= qmax or dk.get("eos"):
                full = True
                dt = time.monotonic() - t0
                if n > f0 and dt > 0 and not dk.get("eos"):
                    fps_dec = round((n - f0) / dt, 1)
                elif not dk.get("eos"):
                    fps_dec = 999.0         # déjà pleine au premier relevé : plus vite que mesurable ici
                break
            time.sleep(0.005)
        with _sync["lock"]:
            rec.update(full=full, decode_fps=fps_dec, queue=int(dk.get("frames") or 0), queue_max=qmax)
    except Exception as e:                                             # noqa: BLE001
        with _sync["lock"]:
            rec.update(state="error", error=str(e)[:200])
        log("sync deck %s: %s" % (key, e), "warning")


def _sync_prepare(key, item, title=None):
    """Prépare une tête pour `key` (ligne × génération, choisi par le contrôleur) sans toucher à
    l'antenne. None = média sans copie sur ce nœud."""
    f = _entry_path_now(item)
    if not f:
        return None
    rec = {{"key": key, "file": f, "asset": item.get("asset"), "title": title or item.get("title"),
           "in": float(item.get("in") or 0.0), "out": item.get("out"), "state": "preparing", "name": None,
           "error": None, "t": time.time()}}
    with _sync["lock"]:
        old = _sync["decks"].get(key)
        _sync["decks"][key] = rec
        if old and old.get("name"):
            _sync["dead"].add(old["name"])
    threading.Thread(target=_sync_prepare_job, args=(key, rec), daemon=True).start()
    return rec


def _sync_drop(keep):
    """Oublie les têtes préparées hors `keep` — jamais celle qui est à l'antenne."""
    act = _nat["po"].get_property("active-deck")
    gone = []
    with _sync["lock"]:
        for k in list(_sync["decks"]):
            d = _sync["decks"][k]
            if k in keep or (d.get("name") and d["name"] == act):
                continue
            gone.append(_sync["decks"].pop(k).get("name"))
        _sync["dead"] |= {{n for n in gone if n}}
    return len(gone)        # le fil de synchronisation les retire dès qu'elles quittent l'antenne


def _metric(k):
    with metrics_lock:
        return metrics.get(k)


def _sync_state():
    try:
        return json.loads(_nat["po"].get_property("sync-state") or "{{}}")
    except Exception:                                                  # noqa: BLE001
        return {{}}


def _sync_view(tai_ns=None):
    # `tai_ns` est relevé à l'ENTRÉE du traitement de la requête, avant tout le reste : l'orchestrateur
    # date la réponse au milieu de l'aller-retour, et un temps de traitement AVANT ce relevé se lirait
    # comme un décalage d'horloge (mesuré : ~1 ms entre deux players d'un même nœud sans cette précaution).
    st = _sync_state() if _sync_capable() else {{}}
    with _sync["lock"]:
        decks = {{k: {{x: d.get(x) for x in ("name", "file", "asset", "title", "in", "out", "state", "error",
                                            "duration", "file_duration", "first_pts", "full", "decode_fps",
                                            "queue", "queue_max")}}
                 for k, d in _sync["decks"].items()}}
        on, group, since, left = _sync["on"], _sync["group"], _sync["since"], _sync["left"]
    return {{"capable": _sync_capable(), "on": on, "group": group, "since": since, "left": left,
             "tai_ns": tai_ns or _tai_ns(), "fps_num": FPS_NUM, "fps_den": FPS_DEN, "scan": SCAN,
             # Format de sortie (une paire fill / key l'exige identique) et cadence d'images NEUVES réellement
             # tenue (une paire n'en tolère aucune répétée).
             "format": {{"width": WIDTH, "height": HEIGHT, "chroma": CHROMA, "bit_depth": BIT_DEPTH,
                         "fps_num": FPS_NUM, "fps_den": FPS_DEN, "scan": SCAN}},
             "fresh_fps": _metric("fresh_fps"), "queue_frames": _native_queue_frames(),
             "witness": st, "decks": decks, "plugin_version": PLUGIN_VERSION}}


def _sync_at(body):
    """Commande DATÉE → élément. Refus EXPLICITE si l'instant n'a pas de sens pour NOTRE horloge."""
    try:
        at = int(body.get("at") or 0)
        m0 = float(body.get("m0") or 0.0)
        speed = max(0.0, min(16.0, float(body.get("speed") or 0.0)))
        cid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {{"ok": False, "error": "at / m0 / speed / id illisibles"}}
    now = _tai_ns()
    if at <= 0 or at > now + SYNC_MAX_AHEAD_S * 1e9 or at < now - SYNC_MAX_LATE_S * 1e9:
        return 409, {{"ok": False, "code": "clock", "tai_ns": now, "at": at,
                     "error": "instant hors fenêtre de l'horloge locale (%+.3f s)" % ((at - now) / 1e9)}}
    deck = ""
    key = body.get("key")
    if key:
        with _sync["lock"]:
            d = _sync["decks"].get(key)
        if not d or not d.get("name"):
            return 409, {{"ok": False, "code": "not_prepared", "error": "tête %s non préparée" % key}}
        deck = d["name"]
    _nat["po"].set_property("schedule", "%d|%d|%s|%.6f|%.6f|%d" % (
        cid, at, deck, m0, speed, 1 if body.get("black") else 0))
    return 200, {{"ok": True, "id": cid, "tai_ns": now, "lead_ms": round((at - now) / 1e6, 2), "deck": deck}}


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


# ─── GLISSER-DÉPOSER (0.39.0) : règle d'antenne ────────────────────────────────────────────────
def _drop(item, f):
    """Un média glissé sur le player. EN LECTURE, on ne coupe JAMAIS l'antenne : le média devient
    le SUIVANT — inséré après l'entrée courante en playlist, `queued` hors playlist (il passe à la
    fin du clip, cf. _handle_eof / _predict_next). À l'arrêt, en pause ou au cue : il est chargé
    directement, calé sur sa première image. Renvoie (« next » | « loaded », index inséré ou -1).
    Plusieurs médias glissés d'un coup vont à la playlist : c'est la console qui en décide."""
    with metrics_lock:
        playing = bool(metrics.get("playing")) and not metrics.get("eof")
    with state_lock:
        on_air = playing and not state["paused"] and not state.get("cue")
        if on_air:
            it = dict(item, file=f)
            if state["pl_index"] >= 0:
                j = state["pl_index"] + 1
                state["playlist"].insert(j, it)
                log("glissé en lecture : %s inséré après l'entrée courante (n° %d)" % (os.path.basename(f), j + 1), "info")
                return "next", j
            state["queued"] = it
            log("glissé en lecture : %s sera le suivant" % os.path.basename(f), "info")
            return "next", -1
        state.update(file=f, asset=item.get("asset"), title=item.get("title"), seek=0.0, paused=False,
                     cue=True, pl_index=-1, in_point=None, out_point=None)
    _recent_add(f)
    restart()
    return "loaded", -1


# ─── SORTIE OSD (0.39.0) : la vidéo du player, informations INCRUSTÉES à l'image près ──────────
# Un flux vidéo SUPPLÉMENTAIRE (<hostname>_osd, dernier port de `wiring.produces`) : chaque grain
# de la sortie antenne, relu dans le même processus au même index, recopié (pleine définition ou
# réduite) et couvert du calque d'informations — nom, temps écoulé / restant (couleurs d'alerte),
# TC du clip, barre de progression avec In/Out, position et reste de la playlist, suivant, état,
# niveaux des sorties routées, cadre d'état. L'index du grain OSD est celui du grain antenne
# (propagation) : l'incrustation ne dérive pas de l'image qu'elle décrit.
#
# ⚠ DÉSACTIVÉ PAR DÉFAUT, et désactivé = ZÉRO ressource : ni fil, ni lecteur, ni écrivain, et le
# flux est RETIRÉ du domaine (pas laissé figé). Activation / désactivation à chaud (/osd).
#
# Coût : le calque n'est REDESSINÉ que quand ce qu'il montre change (compteurs à la seconde →
# ≈ 1 rendu de texte par seconde ; à l'image avec `frames` ou le TC), et n'est POSÉ que sur les
# zones de ses éléments (mélange entier, alpha 0..256). Le reste du grain est une copie.
# Sortie en MODE TRANCHE quand le mode tranche est actif (règle des nouveaux flux) : bande par
# bande, commit progressif ; l'entrée (l'antenne) est publiée d'un bloc par l'élément natif.
OSD_SHM = HOSTNAME + "_osd"
OSD_ELEMENTS = ("border", "state", "title", "elapsed", "remaining", "tc", "progress",
                "pl_pos", "next", "pl_remaining", "levels", "loop")
# x, y : coin haut-gauche en fraction de l'image ; s : hauteur (fraction de la hauteur) ; w : largeur
# (barre de progression). Positions par défaut : informations de clip en bas, playlist en haut.
OSD_DEFAULT = {{
    "enabled": False, "res": "full", "warn_s": 30.0, "alert_s": 10.0, "frames": False, "lang": "fr",
    "elements": {{
        "border":       {{"on": True,  "x": 0.0,  "y": 0.0,  "s": 0.008}},
        "state":        {{"on": True,  "x": 0.02, "y": 0.03, "s": 0.045}},
        "pl_pos":       {{"on": True,  "x": 0.80, "y": 0.03, "s": 0.045}},
        "next":         {{"on": True,  "x": 0.02, "y": 0.10, "s": 0.035}},
        "pl_remaining": {{"on": True,  "x": 0.80, "y": 0.10, "s": 0.035}},
        "levels":       {{"on": True,  "x": 0.94, "y": 0.22, "s": 0.40}},
        "title":        {{"on": True,  "x": 0.02, "y": 0.77, "s": 0.05}},
        "elapsed":      {{"on": True,  "x": 0.02, "y": 0.85, "s": 0.05}},
        "tc":           {{"on": False, "x": 0.38, "y": 0.85, "s": 0.05}},
        "remaining":    {{"on": True,  "x": 0.72, "y": 0.84, "s": 0.065}},
        "progress":     {{"on": True,  "x": 0.02, "y": 0.94, "s": 0.025, "w": 0.96}},
        # Témoin de boucle (0.41.18) : coin haut-droit, AFFICHÉ SEULEMENT quand la boucle est en
        # vigueur pour le clip à l'antenne — quel que soit l'état (pause, cue), là où l'élément
        # « état » ne dit BOUCLE qu'en lecture.
        "loop":         {{"on": True,  "x": 0.91, "y": 0.03, "s": 0.035}},
    }}}}
# Libellés INCRUSTÉS (dans l'image, pas dans l'interface) : le conteneur n'a pas le catalogue i18n
# du cœur — la console pose `lang` d'après la langue de l'exploitant.
_OSD_TXT = {{
    "fr": {{"play": "LECTURE", "pause": "PAUSE", "cue": "CUE", "loop": "BOUCLE", "end": "FIN",
           "stop": "ARRÊT", "next": "Suivant : ", "pl": "Playlist "}},
    "en": {{"play": "PLAY", "pause": "PAUSE", "cue": "CUE", "loop": "LOOP", "end": "END",
           "stop": "STOP", "next": "Next: ", "pl": "Playlist "}}}}
_OSD_COL = {{"play": (40, 200, 90), "pause": (255, 170, 0), "cue": (70, 150, 255), "loop": (0, 200, 220),
            "end": (230, 40, 40), "stop": (140, 140, 140)}}
OSD_FILE = os.path.join(MEDIA_ROOT, ".player", "%s-osd.json" % HOSTNAME)


def _osd_clean(cur, body):
    """Fusionne `body` (partiel) dans la config OSD `cur` → nouvelle config, bornée. Formes courtes
    pour les macros : {{element, on}} / {{element, x, y, s}}."""
    o = json.loads(json.dumps(cur))
    if "enabled" in body:
        o["enabled"] = _as_bool(body.get("enabled"))
    if "res" in body:
        r = str(body.get("res") or "full").strip().lower()
        o["res"] = r if (r in ("full", "half") or re.match(r"^\d{{2,4}}x\d{{2,4}}$", r)) else "full"
    for k, lo, hi in (("warn_s", 0.0, 3600.0), ("alert_s", 0.0, 3600.0)):
        if k in body:
            try:
                o[k] = max(lo, min(hi, float(body[k])))
            except (TypeError, ValueError):
                pass
    if "frames" in body:
        o["frames"] = _as_bool(body.get("frames"))
    if body.get("lang") in _OSD_TXT:
        o["lang"] = body["lang"]
    els = dict(body.get("elements") or {{}})
    if body.get("element") in OSD_ELEMENTS:
        els[body["element"]] = {{k: body[k] for k in ("on", "x", "y", "s", "w") if k in body}}
    for key, e in els.items():
        if key not in OSD_ELEMENTS or not isinstance(e, dict):
            continue
        d = o["elements"].setdefault(key, dict(OSD_DEFAULT["elements"][key]))
        if "on" in e:
            d["on"] = _as_bool(e.get("on"))
        for f, lo, hi in (("x", 0.0, 1.0), ("y", 0.0, 1.0), ("s", 0.002, 0.9), ("w", 0.02, 1.0)):
            if f in e:
                try:
                    d[f] = round(max(lo, min(hi, float(e[f]))), 4)
                except (TypeError, ValueError):
                    pass
    return o


def _osd_load():
    """Défauts ← config de déploiement (`osd`) ← réglages enregistrés sur le volume (dernier état
    choisi par l'exploitant : il survit au redéploiement, comme les récents)."""
    o = _osd_clean(OSD_DEFAULT, CONFIG.get("osd") or {{}})
    try:
        with open(OSD_FILE, "r", encoding="utf-8") as f:
            o = _osd_clean(o, json.load(f))
    except (OSError, ValueError):
        pass
    return o


def _osd_save(o):
    try:
        os.makedirs(os.path.dirname(OSD_FILE), exist_ok=True)
        with open(OSD_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(o, f)
        os.replace(OSD_FILE + ".tmp", OSD_FILE)
    except OSError as e:
        log("réglages OSD non enregistrés : %s" % e, "warning")


def _osd_dims(o):
    """(largeur, hauteur) de la sortie OSD : pleine, moitié, ou « LxH » (≤ la sortie, paire)."""
    r = o.get("res") or "full"
    if r == "half":
        w, h = WIDTH // 2, HEIGHT // 2
    elif "x" in r:
        w, h = (int(v) for v in r.split("x"))
        w, h = min(w, WIDTH), min(h, HEIGHT)
    else:
        w, h = WIDTH, HEIGHT
    q = 4 if INTERLACED else 2                    # chroma entière, champs de hauteur paire
    return max(2, w - w % 2), max(q, h - h % q)


# ── Rendu d'un élément : RGBA (Pillow) → plans Y/Cb/Cr prémultipliés + alpha, en BT.709 limité ──
_osd_fonts = {{}}


# A full font first: Pillow's embedded one has no glyph outside ASCII — « Dégradé.mp4 » showed as
# « D□grad□.mp4 » on air (2026-12-06). DejaVu is in the media image (bobi-media 0.28.3, measured).
_OSD_FONT_FILES = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                   "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf")


def _osd_font(px):
    from PIL import ImageFont
    f = _osd_fonts.get(px)
    if f is None:
        for path in _OSD_FONT_FILES:
            try:
                f = ImageFont.truetype(path, px)
                break
            except OSError:
                continue
        if f is None:
            try:
                f = ImageFont.load_default(size=px)    # Pillow ≥ 10.1 : police vectorielle embarquée (ASCII)
            except TypeError:
                f = ImageFont.load_default()
        _osd_fonts[px] = f
    return f


def _osd_wt():
    """Entier de calcul du mélange : (v·(256−a) + pré) tient en 16 bits pour un plan 8 bits."""
    import numpy as np
    return np.uint16 if BIT_DEPTH <= 8 else np.uint32


def _osd_tile(rgba, x, y):
    """Tuile prête à poser au coin (x, y) : 256−alpha (`ia`) et plans prémultipliés (`ya`, `ua`,
    `va`, chroma sous-échantillonnée), x pair (chroma entière) — y pair aussi en 4:2:0 et en
    entrelacé."""
    import numpy as np
    if not rgba[..., 3].any():
        return None
    h, w = rgba.shape[:2]
    x -= x % 2
    y -= y % (2 if (_CH == 2 or INTERLACED) else 1)
    if w % 2:
        rgba = np.concatenate([rgba, np.zeros((h, 1, 4), rgba.dtype)], axis=1); w += 1
    if h % 2 and (_CH == 2 or INTERLACED):
        rgba = np.concatenate([rgba, np.zeros((1, w, 4), rgba.dtype)], axis=0); h += 1
    rgb = rgba[..., :3].astype(np.float32) / 255.0
    a = (rgba[..., 3].astype(np.uint32) * 256 + 127) // 255
    Y = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
    sc = float(1 << (BIT_DEPTH - 8))
    Yq = np.rint((16.0 + 219.0 * Y) * sc).astype(np.uint32)
    Cb = np.rint((128.0 + 224.0 * (rgb[..., 2] - Y) / 1.8556) * sc).astype(np.uint32)
    Cr = np.rint((128.0 + 224.0 * (rgb[..., 0] - Y) / 1.5748) * sc).astype(np.uint32)
    hx, vy = (1 if CHROMA == "444" else 2), _CH

    def _sub(p):
        if hx == 1 and vy == 1:
            return p.astype(np.float32)
        return p.reshape(p.shape[0] // vy, vy, p.shape[1] // hx, hx).mean(axis=(1, 3))
    WT = _osd_wt()
    ac = np.rint(_sub(a)).astype(np.uint32)
    return {{"x": x, "y": y, "h": h, "w": w, "hc": h // vy, "wc": w // hx,
            "ia": (256 - a).astype(WT), "ya": (Yq * a).astype(WT), "iac": (256 - ac).astype(WT),
            "ua": np.rint(_sub(Cb * a)).astype(WT), "va": np.rint(_sub(Cr * a)).astype(WT)}}


def _osd_text_tile(text, px, color, x, y, bg=170):
    from PIL import Image, ImageDraw
    import numpy as np
    f = _osd_font(px)
    l, t, r, b = f.getbbox(text)
    pad = max(2, px // 6)
    im = Image.new("RGBA", (max(1, r - l) + 2 * pad, max(1, b - t) + 2 * pad), (0, 0, 0, bg))
    ImageDraw.Draw(im).text((pad - l, pad - t), text, font=f, fill=tuple(color) + (255,))
    return _osd_tile(np.asarray(im), x, y)


def _osd_yuv(color):
    """Couleur RGB 8 bits → (Y, Cb, Cr) BT.709 limité, à la profondeur de sortie."""
    r, g_, b = (c / 255.0 for c in color)
    y = 0.2126 * r + 0.7152 * g_ + 0.0722 * b
    sc = float(1 << (BIT_DEPTH - 8))
    return (int(round((16 + 219 * y) * sc)), int(round((128 + 224 * (b - y) / 1.8556) * sc)),
            int(round((128 + 224 * (r - y) / 1.5748) * sc)))


def _osd_box_tile(w, h, color, x, y, alpha=255):
    """Aplat de couleur unie : des SCALAIRES (`uni`), ni tableau ni conversion par pixel — rien à
    refaire quand il bouge (barre de progression, cadre, fonds de texte), et un mélange plus court."""
    x -= x % 2
    q = 2 if (_CH == 2 or INTERLACED) else 1
    y -= y % q
    w, h = max(2, w + w % 2), max(q, h + (-h) % q)
    a = (alpha * 256 + 127) // 255
    Y, Cb, Cr = _osd_yuv(color)
    return {{"uni": True, "x": x, "y": y, "h": h, "w": w, "hc": h // _CH, "wc": w // (1 if CHROMA == "444" else 2),
            "ia": 256 - a, "ya": Y * a, "iac": 256 - a, "ua": Cb * a, "va": Cr * a}}


# Compteurs (écoulé, restant, TC, reste de playlist) : composés de GLYPHES mis en cache, chacun
# rendu et converti une seule fois — un compteur qui change à chaque image ne repasse plus par
# Pillow ni par la conversion de couleur (mesuré 2026-10-11 : ≈ 2,5 ms par redessin avant).
_osd_glyph_cache = {{}}


def _osd_cell(px):
    f = _osd_font(px)
    w = max(f.getlength(c) for c in "0123456789:+-")
    l, t, r, b = f.getbbox("0123456789:+-TCPlay")
    return f, int(w + 1) + int(w + 1) % 2, t, b - t


def _osd_glyph(ch, px, color):
    from PIL import Image, ImageDraw
    import numpy as np
    k = (ch, px, tuple(color))
    t = _osd_glyph_cache.get(k)
    if t is None:
        f, cw, top, hh = _osd_cell(px)
        im = Image.new("RGBA", (cw, hh + hh % 2), (0, 0, 0, 0))
        ImageDraw.Draw(im).text(((cw - f.getlength(ch)) / 2.0, -top), ch, font=f, fill=tuple(color) + (255,))
        t = _osd_tile(np.asarray(im), 0, 0) or {{}}
        if len(_osd_glyph_cache) > 2000:
            _osd_glyph_cache.clear()
        _osd_glyph_cache[k] = t
    return t


def _osd_counter_tiles(text, px, color, x, y, bg=170):
    """Texte à chasse fixe : fond uni et glyphes en cache, FUSIONNÉS en une seule tuile (un seul
    mélange par image, pas un par glyphe sur le fond) — par simple composition « over » en entiers."""
    import numpy as np
    _f, cw, _top, hh = _osd_cell(px)
    pad = max(2, px // 6)
    pad += pad % 2
    b = _osd_box_tile(len(text) * cw + 2 * pad, hh + 2 * pad, (0, 0, 0), x, y, alpha=bg)
    WT = _osd_wt()
    t = dict(b, uni=False)
    for k, n in (("ia", "h"), ("ya", "h"), ("iac", "hc"), ("ua", "hc"), ("va", "hc")):
        wd = b["w"] if n == "h" else b["wc"]
        t[k] = np.full((b[n], wd), b[k], WT)
    hx = 1 if CHROMA == "444" else 2
    for i, ch in enumerate(text):
        g = _osd_glyph(ch, px, color) if ch != " " else None
        if not g:
            continue
        gx, gy = pad + i * cw, pad
        for ia_k, pre_ks, sx, sy in (("ia", ("ya",), gx, gy), ("iac", ("ua", "va"), gx // hx, gy // _CH)):
            gi = g[ia_k]
            hh_, ww_ = gi.shape
            sl = (slice(sy, sy + hh_), slice(sx, sx + ww_))
            bi = t[ia_k][sl].astype(np.uint32)
            for pk in pre_ks:                       # pré_out = pré_glyphe + pré_fond·(256−a_g)/256
                t[pk][sl] = (g[pk].astype(np.uint32) + ((t[pk][sl].astype(np.uint32) * gi) >> 8)).astype(WT)
            t[ia_k][sl] = ((bi * gi) >> 8).astype(WT)   # (1−a_out) = (1−a_fond)(1−a_glyphe)
    return [t]


def _osd_hms(s, frames=False, fps=25, ceil=False):
    import math
    s = max(0.0, float(s or 0.0))
    if frames:
        n = int(math.ceil(s * fps - 1e-6) if ceil else math.floor(s * fps + 1e-6))
        return "%02d:%02d:%02d:%02d" % (n // (3600 * fps), n // (60 * fps) % 60, n // fps % 60, n % fps)
    n = int(math.ceil(s - 1e-6) if ceil else math.floor(s + 1e-6))
    return "%02d:%02d:%02d" % (n // 3600, n // 60 % 60, n % 60)


def _osd_state_key(info):
    if info.get("eof") and not info.get("playing"):
        return "end"
    if info.get("cue"):
        return "cue"
    if info.get("paused"):
        return "pause"
    if not info.get("file"):
        return "stop"
    if info.get("looping"):
        return "loop"
    return "play" if info.get("playing") else "stop"


def _osd_specs(o, info, OW, OH):
    """Ce que montre chaque élément ACTIF : {{clé: (signature, fabrique de tuile(s))}}. La signature
    décide du redessin — seul ce qui a changé repasse par Pillow."""
    import math
    import numpy as np
    L = _OSD_TXT.get(o.get("lang"), _OSD_TXT["fr"])
    E = o["elements"]
    stk = _osd_state_key(info)
    col = _OSD_COL[stk]
    fr = bool(o.get("frames"))
    pos, dur = float(info.get("position") or 0.0), float(info.get("duration") or 0.0)
    ip = info.get("in_point") or 0.0
    end = info.get("out_point") or dur
    # Restant = images APRÈS celle à l'antenne (la position est le début de l'image montrée) : 0 sur
    # la dernière image — « -00:00:01 » y restait affiché en mode secondes (arrondi supérieur).
    rem = max(0.0, end - pos - float(FPS_DEN) / FPS_NUM) if end else 0.0
    out = {{}}

    def on(k):
        return bool((E.get(k) or {{}}).get("on"))

    def geo(k):
        e = E[k]
        return int(e["x"] * OW), int(e["y"] * OH), max(6, int(e["s"] * OH))

    def text(k, s, c, counter=False):
        x, y, px = geo(k)
        if counter:
            out[k] = ((s, tuple(c), x, y, px), lambda: _osd_counter_tiles(s, px, c, x, y))
        else:
            out[k] = ((s, tuple(c), x, y, px), lambda: [_osd_text_tile(s, px, c, x, y)])
    if on("border"):
        th = max(2, int(E["border"]["s"] * OH))

        def _border(th=th, c=col):
            return [_osd_box_tile(OW, th, c, 0, 0), _osd_box_tile(OW, th, c, 0, OH - th),
                    _osd_box_tile(th, OH - 2 * th, c, 0, th), _osd_box_tile(th, OH - 2 * th, c, OW - th, th)]
        out["border"] = ((stk, th), _border)
    if on("state"):
        text("state", L[stk], col)
    if on("loop") and info.get("file") and info.get("looping"):
        text("loop", L["loop"], _OSD_COL["loop"])
    if on("title") and info.get("file"):
        text("title", info.get("title") or os.path.basename(info["file"]), (255, 255, 255))
    if on("elapsed") and info.get("file"):
        text("elapsed", "+" + _osd_hms(pos - ip, fr, FPS), (255, 255, 255), True)
    if on("remaining") and end:
        c = ((230, 40, 40) if rem <= float(o["alert_s"]) else
             (255, 150, 0) if rem <= float(o["warn_s"]) else (255, 255, 255))
        text("remaining", "-" + _osd_hms(rem, fr, FPS, ceil=True), c, True)
    if on("tc") and info.get("file") and info.get("clip_tc"):      # TC du clip : seulement s'il en porte un
        n = int(info.get("clip_tc") or 0) + int(round(pos * FPS))
        text("tc", "%02d:%02d:%02d:%02d" % (n // (3600 * FPS) % 24, n // (60 * FPS) % 60, n // FPS % 60, n % FPS),
             (255, 255, 255), True)
    if on("pl_pos") and info.get("pl_index", -1) >= 0 and info.get("pl_n"):
        text("pl_pos", "%d/%d" % (info["pl_index"] + 1, info["pl_n"]), (255, 255, 255), True)
    if on("next") and info.get("next"):
        text("next", L["next"] + info["next"], (220, 220, 220))
    if on("pl_remaining") and info.get("pl_index", -1) >= 0:
        text("pl_remaining", L["pl"] + "-" + _osd_hms(rem + float(info.get("pl_after") or 0.0), False, FPS, ceil=True),
             (220, 220, 220))
    if on("progress") and dur > 0:
        e = E["progress"]
        x, y = int(e["x"] * OW), int(e["y"] * OH)
        w, h = max(8, int(e.get("w", 0.96) * OW)), max(3, int(e["s"] * OH))
        fill = int(round(w * min(1.0, pos / dur)))
        mi = int(w * min(1.0, ip / dur)) if info.get("in_point") else None
        mo = int(w * min(1.0, end / dur)) if info.get("out_point") else None

        def _bar(x=x, y=y, w=w, h=h, fill=fill, mi=mi, mo=mo, c=col):
            # Aplats seulement (fond, remplissage, repères In/Out) : rien à convertir par pixel.
            t = [_osd_box_tile(w, h, (0, 0, 0), x, y, alpha=150)]
            if fill >= 2:
                t.append(_osd_box_tile(fill, h, c, x, y))
            for m in (mi, mo):
                if m is not None:
                    t.append(_osd_box_tile(3, h, (255, 255, 255), x + max(0, m - 1), y))
            return t
        out["progress"] = ((fill, mi, mo, stk, x, y, w, h), _bar)
    if on("levels"):
        e = E["levels"]
        x, y, hh = int(e["x"] * OW), int(e["y"] * OH), max(10, int(e["s"] * OH))
        outs = [i for i, r in enumerate(info.get("route") or []) if r]
        lv = info.get("levels") or []
        bw = max(3, OW // 220)
        # Niveau crête → dBFS sur -60..0, quantifié à 1/40 : le calque n'est redessiné que si une
        # barre bouge d'un cran (≤ 10 fois par seconde, cf. _osd_render).
        q = tuple(int(max(0.0, min(1.0, (20.0 * math.log10(max(1e-6, float(lv[i]) if i < len(lv) else 0.0))
                                          + 60.0) / 60.0)) * 40) for i in outs)

        def _meters(x=x, y=y, hh=hh, q=q, bw=bw):
            if not q:
                return []
            w = len(q) * (bw + 2) + 2
            rgba = np.zeros((hh, w, 4), np.uint8)
            rgba[...] = (0, 0, 0, 150)
            for i, v in enumerate(q):
                n = int(hh * v / 40)
                if not n:
                    continue
                x0 = 2 + i * (bw + 2)
                col_ = np.zeros((n, 4), np.uint8)
                rows = np.arange(hh - n, hh)
                frac = 1.0 - rows / float(hh)
                col_[:] = (40, 200, 90, 255)
                col_[frac > 0.75] = (255, 200, 0, 255)
                col_[frac > 0.9] = (230, 40, 40, 255)
                rgba[hh - n:, x0:x0 + bw] = col_[:, None, :]
            return [_osd_tile(rgba, x, y)]
        out["levels"] = (q, _meters)
    return out


class _OsdLayer:
    """Calque OSD : tuiles par élément, refaites seulement quand leur signature change."""

    def __init__(self, OW, OH):
        self.OW, self.OH = OW, OH
        self.tiles = {{}}            # clé → (signature, [tuiles])
        self.redraws = 0
        self._lv_t = 0.0

    def update(self, o, info):
        specs = _osd_specs(o, info, self.OW, self.OH)
        now = time.monotonic()
        for k in list(self.tiles):
            if k not in specs:
                del self.tiles[k]
        for k, (sig, make) in specs.items():
            old = self.tiles.get(k)
            if old is not None and old[0] == sig:
                continue
            if k == "levels" and old is not None and now - self._lv_t < 0.1:
                continue                             # niveaux : 10 rafraîchissements/s au plus
            if k == "levels":
                self._lv_t = now
            self.tiles[k] = (sig, [t for t in make() if t is not None])
            self.redraws += 1

    def all(self):
        for _sig, ts in self.tiles.values():
            for t in ts:
                yield t


def _osd_blend(plane, ia, pre, x0, y0, h, w, r_lo, r_hi):
    """dst = (dst·(256−a) + pré) >> 8 sur les lignes [r_lo, r_hi) du plan, là où la tuile tombe ;
    `ia`/`pré` tableaux, ou scalaires pour un aplat. Opérations en place, entier 16 bits en 8 bits."""
    ya, yb = max(y0, r_lo), min(y0 + h, r_hi, plane.shape[0])
    xb = min(x0 + w, plane.shape[1])
    if ya >= yb or xb <= x0:
        return
    reg = plane[ya:yb, x0:xb]
    t = reg.astype(_osd_wt())
    if isinstance(ia, int):
        t *= ia
        t += pre
    else:
        t *= ia[ya - y0:yb - y0, :xb - x0]
        t += pre[ya - y0:yb - y0, :xb - x0]
    t >>= 8
    reg[:] = t


def _osd_rows(t, parity):
    """Lignes LUMA [début, fin) du grain que couvre la tuile (champ : moitié)."""
    if parity is None:
        return t["y"], t["y"] + t["h"]
    return t["y"] // 2, (t["y"] + t["h"] + 1) // 2


def _osd_apply(tiles, Y, U, V, r_lo, r_hi, parity=None):
    """Pose les tuiles sur les lignes LUMA [r_lo, r_hi) d'un grain (plans Y, U, V). `parity` : champ
    d'un grain entrelacé (0 = lignes paires de l'image) — la tuile est prise une ligne sur deux."""
    cv = _CH
    hx = 1 if CHROMA == "444" else 2
    for t in tiles:
        ia, ya, iac, ua, va = t["ia"], t["ya"], t["iac"], t["ua"], t["va"]
        x, y, h, w, hc, wc = t["x"], t["y"], t["h"], t["w"], t["hc"], t["wc"]
        if parity is not None:
            if not t.get("uni"):
                ia, ya, iac, ua, va = ia[parity::2], ya[parity::2], iac[parity::2], ua[parity::2], va[parity::2]
            h, hc, y = (h - parity + 1) // 2, (hc - parity + 1) // 2, y // 2
        _osd_blend(Y, ia, ya, x, y, h, w, r_lo, r_hi)
        _osd_blend(U, iac, ua, x // hx, y // cv, hc, wc, r_lo // cv, -(-r_hi // cv))
        _osd_blend(V, iac, va, x // hx, y // cv, hc, wc, r_lo // cv, -(-r_hi // cv))


def _osd_scaler(src_w, src_h, OW, OHg):
    """Copie (éventuellement réduite) des lignes [r0, r1) d'un plan source vers la sortie. Réduction
    par moitié exacte = vue à pas 2 (copie seule) ; autre rapport = plus proche voisin (np.take)."""
    import numpy as np
    if (OW, OHg) == (src_w, src_h):
        def _full(dst, src, r0, r1, cw=1, chh=1):
            np.copyto(dst[r0:r1], src[r0:r1])
        return _full
    half = (OW * 2 == src_w and OHg * 2 == src_h)
    ri = (np.arange(OHg) * src_h) // OHg
    ci = (np.arange(OW) * src_w) // OW

    def _scaled(dst, src, r0, r1, cw=1, chh=1):
        if half:
            np.copyto(dst[r0:r1], src[2 * r0:2 * r1:2, ::2])
            return
        rr = ri[::chh][r0:r1] // chh if chh > 1 else ri[r0:r1]
        cc = ci[::cw] // cw if cw > 1 else ci
        np.take(np.take(src, rr, axis=0), cc, axis=1, out=dst[r0:r1])
    return _scaled


_osd = {{"cfg": None, "thread": None, "stop": None, "lock": threading.Lock(), "stats": {{}}}}
_osd_slow = {{"t": 0.0, "next": "", "pl_after": 0.0}}


def _osd_info():
    """Instantané de ce que montre l'OSD, pris à CHAQUE grain (le plus lent — suivant, reste de la
    playlist — recalculé deux fois par seconde au plus)."""
    now = time.monotonic()
    with state_lock:
        idx, pl = state["pl_index"], state["playlist"]
        cur = pl[idx] if 0 <= idx < len(pl) else None
        info = {{"file": state["file"], "title": state.get("title"), "paused": state["paused"],
                "cue": bool(state.get("cue")), "in_point": state["in_point"], "out_point": state["out_point"],
                "pl_index": idx, "pl_n": len(pl), "clip_tc": state.get("_clip_tc") or 0,
                "route": list(state["audio"]["route"]),
                "looping": bool((cur and cur.get("loop")) or state["range_loop"]
                                or (idx < 0 and state["loop"] and not state.get("queued")))}}
        if now - _osd_slow["t"] > 0.5:
            _osd_slow["t"] = now
            q = state.get("queued") if idx < 0 else None
            nxt = q
            if nxt is None and idx >= 0 and pl and state["pl_auto"]:
                j = idx + 1
                if j >= len(pl) and state["pl_loop"]:
                    j = 0
                nxt = pl[j] if j < len(pl) else None
            _osd_slow["next"] = ((nxt.get("title") or os.path.basename(nxt.get("file") or "") or nxt.get("asset") or "")
                                 if nxt else "")
            after = 0.0
            for it in (pl[idx + 1:] if idx >= 0 else []):
                d = _dur_cached(_resolve_path(it.get("file") or ""))
                after += max(0.0, (it.get("out") or d) - (it.get("in") or 0.0))
            _osd_slow["pl_after"] = after
        info["next"], info["pl_after"] = _osd_slow["next"], _osd_slow["pl_after"]
    with metrics_lock:
        info.update(position=metrics.get("position", 0.0), duration=metrics.get("duration", 0.0),
                    playing=bool(metrics.get("playing")), eof=bool(metrics.get("eof")),
                    levels=list(metrics.get("levels") or []))
    return info


def _osd_flow_remove(inst):
    """Retire le flux OSD du domaine (désactivé = flux NON présent, pas un flux figé). Le répertoire
    du flux seulement : jamais de ramasse-miettes global (il détruit les flux d'autres processus)."""
    import shutil
    try:
        shutil.rmtree(os.path.join(inst.domain, bobimxl.flow_id(OSD_SHM) + ".mxl-flow"))
    except FileNotFoundError:
        pass
    except Exception as e:                                            # noqa: BLE001
        log("OSD : flux non retiré (%s)" % e, "warning")


def _osd_run(stop, o):
    """Fil de l'OSD : lit chaque grain de l'antenne, écrit le grain OSD au même index."""
    import numpy as np
    OW, OH = _osd_dims(o)
    OHg = OH // 2 if INTERLACED else OH
    Hg = HEIGHT // 2 if INTERLACED else HEIGHT
    dt = np.uint16 if _BPS == 2 else np.uint8
    cw = 1 if CHROMA == "444" else 2
    sh = _out_slice_h(OH, _CH) if (SLICE_MODE and not INTERLACED) else 0
    # L'instance est fermée dans le finally MÊME si l'écrivain échoue : _osd_supervised relance, et
    # chaque instance non fermée garde un fil et un descripteur inotify — 955 relances ont épuisé
    # fs.inotify.max_user_instances de dell-1 (stills, 2026-10-20), plus aucun conteneur MXL n'y démarrait.
    inst = bobimxl.Instance()
    writer = reader = None
    scale_y = _osd_scaler(WIDTH, Hg, OW, OHg)
    reduced = (OW, OHg) != (WIDTH, Hg)
    layer = _OsdLayer(OW, OH)
    n_in = WIDTH * Hg
    n_c = (WIDTH // cw) * (Hg // _CH)
    o_y = OW * OHg
    o_c = (OW // cw) * (OHg // _CH)
    period_ns = int(1e9 * FPS_DEN / FPS_NUM / (2 if INTERLACED else 1))
    last = None
    win_t, win_n, win_ms = time.monotonic(), 0, 0.0
    try:
        writer = bobimxl.Writer(inst, OSD_SHM, OW, OH, CHROMA, BIT_DEPTH, FPS_NUM, FPS_DEN, interlace=SCAN,
                                **({{"slice_height": sh}} if sh else {{}}))
        log("OSD : en service (%dx%d%s)" % (OW, OH, ", tranches de %d lignes" % sh if sh else ""), "info")
        while not stop.is_set():
            if reader is None:
                try:
                    reader = bobimxl.Reader(inst, VIDEO_SHM)
                except Exception:
                    time.sleep(0.2)
                    continue
            h = reader.head_index()
            if h == bobimxl.MXL_UNDEFINED_INDEX:
                time.sleep(0.02)
                continue
            want = h if (last is None or h > last + 2 or h < last) else last + 1
            g = reader.get(want, timeout_ns=2 * period_ns)
            if g is None:
                time.sleep(0.001)
                continue
            t0 = time.perf_counter()
            idx, _gi, view = g
            last = idx
            cfg = _osd["cfg"] or o
            layer.update(cfg, _osd_info())
            tiles = list(layer.all())
            src = view.view(dt)
            Yi = src[:n_in].reshape(Hg, WIDTH)
            Ui = src[n_in:n_in + n_c].reshape(Hg // _CH, WIDTH // cw)
            Vi = src[n_in + n_c:n_in + 2 * n_c].reshape(Hg // _CH, WIDTH // cw)
            _oi, gi_o, vw = writer.open_grain(src_index=idx)
            dst = vw.view(dt)
            Yo = dst[:o_y].reshape(OHg, OW)
            Uo = dst[o_y:o_y + o_c].reshape(OHg // _CH, OW // cw)
            Vo = dst[o_y + o_c:o_y + 2 * o_c].reshape(OHg // _CH, OW // cw)
            par = (idx & 1) if INTERLACED else None
            bands = [(k * sh, (k + 1) * sh) for k in range(OHg // sh)] if sh else [(0, OHg)]
            # Tuiles réparties par bande UNE fois par grain : une bande ne parcourt que les siennes
            # (sinon chaque bande essayait chaque tuile — 1000 appels par image en 1080 tranché).
            spans = [(t, _osd_rows(t, par)) for t in tiles]
            try:
                if reduced:
                    # Réduction : d'UN bloc (un appel numpy par plan) — bande par bande, les
                    # appels coûtaient plus que le travail (mesuré 2026-10-11 : 11,8 ms par image
                    # en 1280×720 tranché, contre 4,4 ms en pleine définition). Les bandes ne font
                    # plus que poser le calque et publier.
                    scale_y(Yo, Yi, 0, OHg)
                    scale_y(Uo, Ui, 0, OHg // _CH, cw, _CH)
                    scale_y(Vo, Vi, 0, OHg // _CH, cw, _CH)
                for k, (r0, r1) in enumerate(bands):
                    if not reduced:
                        scale_y(Yo, Yi, r0, r1)
                        scale_y(Uo, Ui, r0 // _CH, r1 // _CH, cw, _CH)
                        scale_y(Vo, Vi, r0 // _CH, r1 // _CH, cw, _CH)
                    mine = [t for t, (a0, a1) in spans if a0 < r1 and a1 > r0]
                    if mine:
                        _osd_apply(mine, Yo, Uo, Vo, r0, r1, par)
                    if sh and k + 1 < len(bands):
                        writer.commit(gi_o, valid_slices=k + 1)   # bande k publiée : l'aval démarre
            finally:
                writer.commit(gi_o)
            win_n += 1
            win_ms += (time.perf_counter() - t0) * 1e3
            if time.monotonic() - win_t >= 1.0:
                dtw = time.monotonic() - win_t
                _osd["stats"] = {{"fps": round(win_n / dtw, 1), "render_ms": round(win_ms / max(1, win_n), 2),
                                 "redraws_s": round(layer.redraws / dtw, 1), "width": OW, "height": OH,
                                 "slice_height": sh}}
                layer.redraws = 0
                win_t, win_n, win_ms = time.monotonic(), 0, 0.0
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
        _osd_flow_remove(inst)
        try:
            inst.close()
        except Exception:
            pass
        _osd["stats"] = {{}}
        log("OSD : arrêté, flux %s retiré" % OSD_SHM, "info")


def _osd_supervised(stop, o):
    """Le fil OSD ne doit pas mourir en silence : relance après une exception, tant qu'il est voulu."""
    delay = 0.5
    while not stop.is_set():
        t0 = time.monotonic()
        try:
            _osd_run(stop, o)
        except Exception:
            import traceback
            # Une erreur de configuration ne se corrige pas seule : délai doublé jusqu'à 30 s,
            # remis à 1 s si le fil a tenu une minute.
            delay = 1.0 if time.monotonic() - t0 > 60 else min(30.0, delay * 2)
            log("OSD : exception — relance dans %d s\n%s" % (delay, traceback.format_exc()), "error")
            stop.wait(delay)


def _osd_apply_cfg(new, persist=True):
    """Nouvelle config OSD : démarre / arrête / redémarre le fil seulement si `enabled` ou la
    définition changent ; le reste (éléments, seuils) s'applique au grain suivant."""
    with _osd["lock"]:
        old = _osd["cfg"] or {{}}
        _osd["cfg"] = new
        restart_needed = (bool(new.get("enabled")) != bool(old.get("enabled"))
                          or _osd_dims(new) != _osd_dims(old or new) or _osd["thread"] is None)
        if restart_needed or not new.get("enabled"):
            if _osd["thread"] is not None:
                _osd["stop"].set()
                _osd["thread"].join(timeout=5)
                _osd["thread"] = _osd["stop"] = None
            if new.get("enabled"):
                stop = threading.Event()
                th = threading.Thread(target=_osd_supervised, args=(stop, new), name="osd", daemon=True)
                _osd["stop"], _osd["thread"] = stop, th
                th.start()
    if persist:
        _osd_save(new)
    return new


def _state_doc():
    """Document /state (servi par GET /state et poussé par GET /events)."""
    with state_lock: s = dict(state)
    with metrics_lock: m = dict(metrics)
    # playlist enrichie : durée (cache) par clip pour les colonnes TC/Antenne
    # `avail` : « here » (copie sur ce nœud) | « missing » (à rapatrier, cf. console).
    pl_out = []
    for it in s["playlist"]:
        av = _entry_avail(it)
        d = _dur_cached(_resolve_path(it.get("file"))) if av == "here" else 0.0
        pl_out.append(dict(it, duration=round(d, 2), avail=av))
    q = s.get("queued")
    return {{
        "file": s["file"], "asset": s.get("asset"), "title": s.get("title"),
        "queued": dict(q, avail=_entry_avail(q)) if q else None,
        "loop": s["loop"], "paused": s["paused"],
        "playing": m["playing"], "fps": m["fps"], "fresh_fps": m.get("fresh_fps", 0.0),
        "slots_missed": m.get("slots_missed", 0),
        "position": m.get("position", 0.0), "duration": m.get("duration", 0.0),
        "speed": s["speed"], "eof": m.get("eof", False),
        "in_point": s["in_point"], "out_point": s["out_point"],
        "range_loop": s["range_loop"],
        "playlist": pl_out, "pl_index": s["pl_index"],
        "pl_name": s["pl_name"], "pl_id": s["pl_id"], "pl_dirty": _pl_sig(s["playlist"]) != s["_pl_saved"],
        "pl_auto": s["pl_auto"], "pl_loop": s["pl_loop"],
        "end_action": s["end_action"], "audio": s["audio"],
        "monitor_output": bool(_nat.get("monitor")),
        "audio_sources": _audio_sources(),
        "audio_source_count": len(_audio_sources()),   # condition de macro (« clip à 16 pistes »)
        "audio_tracks": m.get("audio_tracks", []), "has_video": m.get("has_video", True),
        "antenna_tc": s["antenna_tc"],
        "levels": m.get("levels", [0.0]*A_CHANNELS),
        "source": m.get("source"),
        "output": {{"width": WIDTH, "height": HEIGHT, "fps": FPS, "rate": [FPS_NUM, FPS_DEN], "scan": SCAN}},
        "format_warning": m.get("format_warning", ""),
        # Version LUE du média chargé (« original » ou une clé de version ; None = fichier sans
        # identité) : la console dit si l'antenne lit l'original ou une copie transcodée.
        "version": _version_of_path(s.get("file") or ""),
        # Sortie OSD : réglages, flux (absent = désactivé), coût mesuré (cf. _osd_run).
        "osd": _osd["cfg"], "osd_enabled": bool((_osd["cfg"] or {{}}).get("enabled")),
        "osd_flow": OSD_SHM if (_osd["cfg"] or {{}}).get("enabled") else None,
        "osd_stats": dict(_osd["stats"]),
        # Sortie key : demandée, active (élément capable), flux, et si l'image à l'antenne
        # porte une couche alpha (faux = key opaque : le clip n'a pas de transparence).
        "key_output": KEY_OUT, "key_flow": KEY_SHM if _key_on() else None,
        "key_alpha": bool(_nat["po"].get_property("key-alpha")) if (_key_on() and _nat.get("po")) else False,
        "video_max_gap_ms": m.get("video_max_gap_ms", 0.0),
        # Lecture en différé d'un fichier en cours d'enregistrement : `duration` croît,
        # `behind_live_s` = retard sur ce qui est déjà écrit (conditions de macro).
        "recording_source": m.get("recording_source", False),
        "behind_live_s": m.get("behind_live_s"),
        "growing_stalled": m.get("growing_idle", False),
        "media_root": MEDIA_ROOT,
        "log_level": LOG_LEVEL,   # lisible en condition de macro
        "plugin_version": PLUGIN_VERSION,
        # Lecture synchrone (app/sync_groups.py) : membre d'un groupe, et depuis quand.
        "sync": {{"on": _sync["on"], "group": _sync["group"], "left": _sync["left"]}},
        "mxl_lib": _mxl_lib_state()}}


# ─── Flux d'état poussé : GET /events (0.41.24) ──────────────────────────────────────────────
# Le RELAIS D'ÉTAT de l'orchestrateur (app/state_relay.py) tient UN abonnement par conteneur et le
# partage entre ses lecteurs (pupitre Dyvi, macros, ATEM, navigateurs) : sans flux, chacun relisait
# /state. Modèle : le mixer (0.23.28). Chaque bloc `data:` est le document /state COMPLET.
# Un changement, c'est : toute requête POST traitée (_events_bump), OU un changement vu par la
# lecture (fin de clip, playlist qui avance, `playing`) relevé sur une SIGNATURE — le document sans
# ses champs MESURÉS (EVENTS_VOLATILE : position, niveaux, cadences…), qui bougent à chaque image et
# ne déclenchent rien. Le manifeste les déclare `volatile` : le relais ne les sert jamais, un
# lecteur qui en a besoin relit /state. Signature relevée toutes les EVENTS_POLL_S (0,25 s : un
# geste au pupitre est poussé sans attente par le POST ; seule la fin de clip attend ce délai), et
# calculée UNE fois pour tous les abonnés (_events_snapshot).
EVENTS_POLL_S = 0.25
EVENTS_KEEPALIVE_S = 1.0       # le relais tient la source pour perdue après 3 s de silence
EVENTS_MAX_CLIENTS = 8
EVENTS_VOLATILE = ("position", "duration", "levels", "fps", "fresh_fps", "slots_missed",
                   "video_max_gap_ms", "behind_live_s", "growing_stalled", "osd_stats")
_events_cv = threading.Condition()
_events_rev = [0]
_events_clients = [0]
_events_lock = threading.Lock()
_events_last = {{"t": 0.0, "sig": None, "raw": None}}


def _events_bump():
    with _events_cv:
        _events_rev[0] += 1
        _events_cv.notify_all()


def _events_snapshot(force=False):
    """(signature, octets JSON) du document /state, recalculés au plus une fois par EVENTS_POLL_S
    pour tous les abonnés ; `force` après un POST (le geste doit partir tout de suite)."""
    with _events_lock:
        now = time.monotonic()
        if force or _events_last["raw"] is None or now - _events_last["t"] >= EVENTS_POLL_S * 0.9:
            d = _state_doc()
            _events_last.update(t=now, raw=json.dumps(d).encode(),
                                sig=json.dumps({{k: v for k, v in d.items() if k not in EVENTS_VOLATILE}},
                                               sort_keys=True, default=str))
        return _events_last["sig"], _events_last["raw"]


# Le port de contrôle sert le flux en continu : il passe en serveur MULTI-FIL (0.41.24) — un seul
# fil aurait bloqué toutes les commandes tant qu'un flux est ouvert. Les requêtes ordinaires restent
# traitées UNE PAR UNE (_ctl_serial), comme avant : aucun gestionnaire n'a été écrit pour tourner en
# parallèle d'un autre (restart(), playlist, synchro…). Seul /events, qui ne fait que lire, y échappe.
_ctl_serial = threading.Lock()

# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler

class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        with ffmpeg_log_lock: payload["ffmpeg_log"] = list(ffmpeg_log)
        # Avance des index émis sur la grille TAI (bobimxl.index_report, grid_ms en ms signées, positif =
        # futur) : seul témoin d'une sortie écrite dans le futur, la cadence restant parfaite.
        payload["index_ahead"] = bobimxl.index_report()
        if _nat.get("po") is not None:
            payload.update(_grid_rt_state())
        if _DW is not None:
            payload["deadline"] = _DW.report()       # cf. DEADLINE WITNESS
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
        if self.path.split("?", 1)[0] == "/events":
            return self._events()
        with _ctl_serial:
            self._do_get()

    def do_POST(self):
        try:
            with _ctl_serial:
                self._do_post()
        finally:
            _events_bump()

    def _events(self):
        with _events_cv:
            busy = _events_clients[0] >= EVENTS_MAX_CLIENTS
            if not busy:
                _events_clients[0] += 1
        if busy:
            return self._reply(503, {{"error": "too many event streams"}})
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            rev, sig, last_tx = None, None, 0.0
            while True:
                with _events_cv:
                    if _events_rev[0] == rev:
                        _events_cv.wait(EVENTS_POLL_S)
                    cur_rev = _events_rev[0]
                cur_sig, raw = _events_snapshot(force=cur_rev != rev)
                now = time.monotonic()
                if cur_rev != rev or cur_sig != sig:
                    rev, sig = cur_rev, cur_sig
                    self.wfile.write(b"data: " + raw + b"\n\n")
                    self.wfile.flush()
                    last_tx = now
                elif now - last_tx >= EVENTS_KEEPALIVE_S:
                    self.wfile.write(b": ka\n\n")
                    self.wfile.flush()
                    last_tx = now
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _events_cv:
                _events_clients[0] -= 1

    def _do_get(self):
        t_in = _tai_ns()
        path = self.path.split("?", 1)[0]
        if path == "/sync":
            return self._reply(200, _sync_view(t_in))
        if path == "/pl_entries":
            # Entrées de la playlist courante pour le sélecteur d'action « aller à l'entrée N ».
            with state_lock: pl = list(state["playlist"])
            items = [{{"value": i,
                       "label": (it.get("title") or os.path.basename(it.get("file") or "") or it.get("asset")
                                 or ("Entrée %d" % (i + 1)))}}
                     for i, it in enumerate(pl)]
            return self._reply(200, {{"items": items}})
        if path == "/state":
            self._reply(200, _state_doc())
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
            self._reply(200, {{"files": _list_files(), "recent": rec, "media_root": MEDIA_ROOT}})
        elif path == "/lists":
            self._reply(200, {{"lists": _list_playlists(), "dir": PLAYLIST_DIR}})
        elif path == "/listfile":
            # Contenu d'un ANCIEN fichier de playlist (dossier Playlist du volume), pour l'importer
            # dans la base des médias depuis l'interface.
            fn = _safe_list_name((self._qs().get("name") or [""])[0])
            full = os.path.join(PLAYLIST_DIR, fn) if fn else ""
            try:
                with open(full, encoding="utf-8") as f:
                    self._reply(200, {{"ok": True, "name": fn[:-5], "data": json.load(f)}})
            except (OSError, ValueError) as e:
                self._reply(404, {{"ok": False, "error": "playlist illisible : %s" % e}})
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

    def _sync_post(self, path, body):
        if not _sync_capable():
            return self._reply(409, {{"ok": False, "code": "no_element",
                                      "error": "élément bobiplayout sans commandes datées (image média < 0.28)"}})
        if path == "/sync/enter":
            _sync_enter(str(body.get("group") or ""))
            return self._reply(200, _sync_view())
        if path == "/sync/leave":
            return self._reply(200, {{"ok": True, "left": _sync_leave(str(body.get("reason") or "controller"))}})
        if not _sync["on"]:
            return self._reply(409, {{"ok": False, "code": "not_in_sync", "error": "player hors lecture synchrone"}})
        if path == "/sync/prepare":
            key = str(body.get("key") or "").strip()
            if not key:
                return self._reply(400, {{"ok": False, "error": "key requis"}})
            item = _adopt_identity([_pl_item(body)])[0]
            if not (item["file"] or item["asset"]):
                return self._reply(400, {{"ok": False, "error": "fichier ou asset requis"}})
            with _sync["lock"]:
                n_live = len([d for d in _sync["decks"].values() if d.get("key") != key])
            if n_live >= SYNC_MAX_DECKS:
                return self._reply(409, {{"ok": False, "code": "too_many_decks",
                                          "error": "%d têtes déjà préparées" % n_live}})
            rec = _sync_prepare(key, item, body.get("title"))
            if rec is None:
                return self._reply(409 if item["asset"] else 400, {{"ok": False, "missing": bool(item["asset"]),
                                   "asset": item["asset"], "error": "média sans copie sur ce nœud" if item["asset"]
                                   else "fichier manquant"}})
            return self._reply(202, {{"ok": True, "key": key, "file": rec["file"]}})
        if path == "/sync/at":
            code, d = _sync_at(body)
            return self._reply(code, d)
        if path == "/sync/cancel":
            cmd = ("cancel|%d" % int(body["id"])) if body.get("id") else "clear"
            _nat["po"].set_property("schedule", cmd)
            return self._reply(200, {{"ok": True}})
        if path == "/sync/drop":
            return self._reply(200, {{"ok": True, "dropped": _sync_drop(set(body.get("keep") or []))}})
        return self._reply(404, {{"error": "not found"}})

    def _do_post(self):
        body = self._read()
        path = self.path.split("?", 1)[0]
        if path.startswith("/sync/"):
            return self._sync_post(path, body)
        if _sync["on"] and path in _SYNC_TAKEOVER:
            # Geste de transport ordinaire sur un player en lecture synchrone : il en SORT (reprise
            # en main), et le contrôleur le constate au /sync (« left ») et le signale.
            _sync_leave("operator:%s" % path)
        if path == "/play":
            with state_lock: state["paused"] = False
            self._reply(200, {{"ok": True}})
        elif path == "/pause":
            # {{toggle: true}} = BASCULE Lecture / Pause (une touche de pupitre n'a qu'un geste ;
            # recette du 29/10, même modèle que « Boucle (bascule) ») ; sans toggle : pause.
            with state_lock:
                state["paused"] = (not state["paused"]) if body.get("toggle") else True
                paused = state["paused"]
            self._reply(200, {{"ok": True, "paused": paused}})
        elif path == "/loop":
            # {{toggle: true}} bascule (une touche de pupitre n'a qu'un geste) ; sinon {{loop: bool}}.
            # PAS de restart() : la boucle n'est lue qu'en fin de clip (_handle_eof) et la tête
            # suivante se re-prépare d'elle-même (_predict_sig). Relancer ramenait la lecture à son
            # point de départ à chaque appui (constaté par l'utilisateur, 28/10).
            with state_lock:
                state["loop"] = (not state["loop"]) if body.get("toggle") else bool(body.get("loop", True))
                on = state["loop"]
            self._reply(200, {{"ok": True, "loop": on}})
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
        elif path == "/file":
            # `file` (chemin vu par le conteneur) et/ou `asset` (identité : la copie présente ICI
            # fait foi) ; `title` = titre de la fiche, pour l'OSD. Sans copie ici : 409 `missing`,
            # la console rapatrie (copie vérifiée) puis recharge.
            item = _adopt_identity([_pl_item(body)])[0]
            _rescan_asked(body)
            f = _entry_path_now(item)
            if not f:
                return self._reply(409 if item["asset"] else 400, {{"ok": False, "missing": bool(item["asset"]),
                                   "asset": item["asset"], "error": "média sans copie sur ce nœud" if item["asset"]
                                   else "fichier manquant"}})
            _recent_add(f)
            with state_lock:
                state.update(file=f, asset=item["asset"], title=item["title"], seek=0.0, paused=False,
                             # `cue` : chargé calé sur sa 1re image, en pause (geste « charger » de la
                             # bibliothèque) ; sans, le média part à l'antenne (comportement historique).
                             cue=bool(body.get("cue")),
                             pl_index=-1,             # charger un fichier sort du mode playlist
                             in_point=None, out_point=None)
            restart()
            self._reply(200, {{"ok": True, "file": f}})
        elif path == "/drop":
            # GLISSER un média sur le player : règle d'antenne (cf. _drop).
            item = _adopt_identity([_pl_item(body)])[0]
            _rescan_asked(body)
            f = _entry_path_now(item)
            if not f:
                return self._reply(409 if item["asset"] else 400, {{"ok": False, "missing": bool(item["asset"]),
                                   "asset": item["asset"], "error": "média sans copie sur ce nœud" if item["asset"]
                                   else "fichier manquant"}})
            mode, j = _drop(item, f)
            self._reply(200, {{"ok": True, "mode": mode, "pl_index": j, "file": f}})
        elif path == "/queue":
            # Le SUIVANT hors playlist : {{clear: true}} l'annule ; sinon un média (file/asset).
            if body.get("clear"):
                with state_lock: state["queued"] = None
                return self._reply(200, {{"ok": True, "queued": None}})
            item = _adopt_identity([_pl_item(body)])[0]
            if not (item["file"] or item["asset"]):
                return self._reply(400, {{"ok": False, "error": "fichier ou asset requis"}})
            with state_lock:
                state["queued"] = item
            self._reply(200, {{"ok": True, "queued": item}})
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
            items = _adopt_identity([_pl_item(x) for x in (body.get("files") or [])])
            items = [it for it in items if it["file"] or it["asset"]]
            with state_lock:
                state["playlist"] = items
                state["_ant_frames"] = 0; _native_antenna_reset()
                if state["pl_index"] >= len(items):
                    state["pl_index"] = -1
            threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            self._reply(200, {{"ok": True, "playlist": items}})
        elif path == "/pl_add":
            item = _adopt_identity([_pl_item(body)])[0]
            if not (item["file"] or item["asset"]):
                self._reply(400, {{"ok": False, "error": "fichier manquant"}}); return
            with state_lock:
                state["playlist"].append(item)
                idx = len(state["playlist"]) - 1
            threading.Thread(target=_probe_playlist_durations, daemon=True).start()
            self._reply(200, {{"ok": True, "pl_index": idx, "file": item["file"], "asset": item["asset"]}})
        elif path == "/pl_new":
            # NOUVELLE playlist (décision du 2026-11-07) : vide le PLAYER par défaut — playlist,
            # suivant ET média, noir à l'antenne. `keep_current` : le média en cours continue,
            # détaché de la playlist (pl_index -1).
            keep = bool(body.get("keep_current"))
            with state_lock:
                state.update(playlist=[], pl_index=-1, queued=None, pl_name="", pl_id="", _pl_saved=_pl_sig([]),
                             _ant_frames=0)
                if not keep:
                    state.update(file="", asset=None, title=None, in_point=None, out_point=None,
                                 seek=0.0, paused=False, cue=False)
            _native_antenna_reset()
            if not keep:
                restart()
            self._reply(200, {{"ok": True, "kept": keep}})
        elif path == "/pl_mark":
            # La playlist chargée EST, telle quelle, la fiche {{id, name}} de la base des médias : l'interface
            # vient de l'y enregistrer, ou de l'en charger (le conteneur n'écrit pas dans la base).
            with state_lock:
                state["pl_id"] = str(body.get("id") or "")
                state["pl_name"] = str(body.get("name") or "")
                state["_pl_saved"] = _pl_sig(state["playlist"])
            self._reply(200, {{"ok": True}})
        elif path == "/pl_move":
            # DÉPLACER des lignes (glisser, Alt+↑/↓, macro) : {{indices:[…] | index, to}} (avant
            # l'entrée `to` de la liste d'origine) ou {{…, position}} (rang d'arrivée).
            try:
                raw = body.get("indices") if body.get("indices") is not None else [body.get("index")]
                idx = [int(x) for x in raw]
                to = None if body.get("to") is None else int(body.get("to"))
                pos = None if body.get("position") is None else int(body.get("position"))
                if to is None and pos is None:
                    raise ValueError
            except (TypeError, ValueError):
                return self._reply(400, {{"ok": False, "error": "indices et to (ou position) attendus"}})
            with state_lock:
                ok = _pl_move(idx, to, pos)
                cur = state["pl_index"]
            if not ok:
                return self._reply(400, {{"ok": False, "error": "index hors playlist"}})
            self._reply(200, {{"ok": True, "pl_index": cur}})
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
            missing = None
            with state_lock:
                pl = state["playlist"]
                ok = 0 <= i < len(pl)
                f = _entry_path(pl[i]) if ok else ""
                if ok and not f:
                    ok, missing = False, pl[i].get("asset") or pl[i].get("file")
                elif ok:
                    state.update(_entry_updates(pl[i], f, i))
                    state["cue"] = (not play)   # cue => 1re image puis re-pause
            if ok: restart()
            if missing:
                return self._reply(409, {{"ok": False, "missing": True, "asset": missing,
                                          "error": "média sans copie sur ce nœud"}})
            self._reply(200 if ok else 400, {{"ok": ok, "pl_index": state["pl_index"]}})
        elif path == "/plnext" or path == "/plprev":
            # Navigation : play=True garde la lecture, sinon cale en pause sur la 1re image.
            step = 1 if path == "/plnext" else -1
            play = bool(body.get("play", False))
            with state_lock:
                pl = state["playlist"]; i = state["pl_index"]; ok = False
                # Une entrée sans copie sur ce nœud est SAUTÉE (dans le sens de la navigation).
                for _n in range(len(pl)):
                    if i < 0 and _n == 0: i = 0
                    else: i = i + step
                    if i >= len(pl): i = 0 if state["pl_loop"] else len(pl) - 1
                    if i < 0: i = len(pl) - 1 if state["pl_loop"] else 0
                    f = _entry_path(pl[i])
                    if f:
                        state.update(_entry_updates(pl[i], f, i))
                        state["cue"] = (not play)
                        ok = True
                        break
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
        elif path == "/osd":
            # Sortie OSD : {{enabled, res, warn_s, alert_s, frames, lang, elements:{{clé: {{on,x,y,s,w}}}}}},
            # partiel ; formes courtes {{element, on}}. Activation / désactivation à chaud.
            new = _osd_apply_cfg(_osd_clean(_osd["cfg"] or _osd_load(), body))
            self._reply(200, {{"ok": True, "osd": new}})
        elif path == "/log_level":
            # Verbosité À CHAUD (pas de redéploiement) : instruction d'incident. Le niveau
            # PERSISTANT reste le champ `log_level` du config_schema ; celui-ci est volatil.
            ok = set_log_level(body.get("level") or body.get("log_level"))
            self._reply(200 if ok else 400, {{"ok": ok, "log_level": LOG_LEVEL}})
        else:
            self._reply(404, {{"error": "not found"}})
    def log_message(self, *a): pass


# ─── Serveurs et démarrage (les gardes hors ligne exécutent le script jusqu'ici) ──────────────
try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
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

# ─── Témoin du BUS : ce qui est réellement écrit, lu comme le lirait un consommateur ──────────
# `fps` venait du compteur de l'élément : il dit ce que l'élément CROIT publier. Le 2026-10-22 une
# sortie SDI rejouait une trame figée alors que le player annonçait 50 i/s et frame_index 0 — rien,
# côté player, ne permettait de dire « j'écris » (la cause était chez le consommateur, mais il a
# fallu le prouver depuis l'aval). Ici : head des flux vidéo et audio lus sur le bus, une fois par
# seconde ; `fps` = débit vidéo constaté, `frame_index` = head vidéo, `bus_audio_sps` = échantillons/s.
_bus = {{"ok": False}}


def _bus_witness():
    inst = bobimxl.Instance()
    vr = ar = None
    last = None
    try:
        while True:
            time.sleep(1.0)
            try:
                if vr is None:
                    vr = bobimxl.Reader(inst, VIDEO_SHM)
                if ar is None and A_CHANNELS:
                    try:
                        ar = bobimxl.AudioReader(inst, AUDIO_SHM)
                    except Exception:                                    # noqa: BLE001
                        ar = None                                        # pas (encore) d'audio
                hv = vr.head_index()
                ha = ar.head_index() if ar is not None else None
            except Exception:                                            # noqa: BLE001
                vr = ar = None                                           # flux recréé / absent
                _bus["ok"] = False
                last = None
                continue
            now = time.monotonic()
            if hv == bobimxl.MXL_UNDEFINED_INDEX:
                hv = None
            if ha == bobimxl.MXL_UNDEFINED_INDEX:
                ha = None
            if last is not None and hv is not None:
                dt = now - last[0]
                vfps = max(0.0, (hv - last[1]) / dt) if last[1] is not None else 0.0
                asps = (max(0.0, (ha - last[2]) / dt) if (ha is not None and last[2] is not None) else None)
                with metrics_lock:
                    metrics["fps"] = round(vfps, 1)
                    metrics["frame_index"] = int(hv)
                    metrics["bus_audio_sps"] = None if asps is None else int(asps)
                _bus["ok"] = True
            last = (now, hv, ha)
    finally:
        _bus["ok"] = False
        try:
            inst.close()
        except Exception:                                                # noqa: BLE001
            pass


if _GENLOCK_OFF_ASKED:
    log("config genlock=off ignorée : le mode non genlocké est retiré depuis 0.24.0", "warning")
_native_start()

# Identités des médias du volume : une fois ici (la playlist de déploiement et le fichier à charger
# s'y résolvent), puis tenues à jour en tâche de fond.
try:
    _asset_refresh()
except Exception as e:                                                # noqa: BLE001
    log("index des médias : %s" % e, "warning")
_adopt_identity(state["playlist"])
if (state["file"] or "").startswith(ASSET_PREFIX):
    _it0 = _pl_item(state["file"])
    state.update(file=_entry_path(_it0), asset=_it0["asset"])
_supervised(_asset_watch)
_supervised(_bus_witness)
# OSD : désactivé par défaut ; sinon (choix enregistré de l'exploitant) relancé tel quel.
_osd_apply_cfg(_osd_load(), persist=False)

if state["playlist"]:
    threading.Thread(target=_probe_playlist_durations, daemon=True).start()

if (state["file"] or "").strip():
    restart()

while True:
    time.sleep(1)
