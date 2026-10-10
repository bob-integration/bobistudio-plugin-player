# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Player plugin (broadcast) — lit un fichier/URL/playlist avec GStreamer et PRODUIT
# un shm vidéo (YUV) + un shm audio (s24be 8ch) au format ring MXL exact consommé par
# streamer / mixer / color_corrector.
#
# v0.6.0 : MOTEUR GStreamer (remplace ffmpeg). Décodage via uridecodebin → deux appsink
#   (vidéo + audio) SYNCHRONISÉS sur l'horloge du pipeline (sync=true) → calage A/V
#   DÉTERMINISTE (l'horloge GStreamer cadence les deux essences, plus de -re/-itsoffset).
#   Transport/playlist/rundown/VU/marques inchangés. ffmpeg reste utilisé pour ffprobe
#   (durées) et les vignettes de scrub uniquement.
#
# Tout ce fichier est un TEMPLATE str.format() : les SEULS placeholders sont config,
# hostname, plugin_version (accolades simples). TOUTE autre accolade littérale DOIT être
# doublée, sinon str.format l'interprète comme un champ.
# ─────────────────────────────────────────────────────────────────────────────
import os, struct, time, json, signal, threading, subprocess, collections
import numpy as np
import bobimxl   # migration MXL : vidéo (Writer) + audio (AudioWriter) + ANC (data Writer) — Phases 1/3


def _mxl_lib_state():
    """Variante libmxl réellement chargée (baseline / x86-64-v3) — diagnostic seul, ne doit
    JAMAIS faire échouer /state."""
    try:
        return bobimxl.lib_info()
    except Exception:
        return None

try:
    import numpy as _np
except Exception:
    _np = None

# Arènes malloc BORNÉES (mesuré 2026-10-11, player natif dans sa limite de 2 Go) : chaque fil de
# streaming GStreamer (démuxeur, décodeur et ses fils, une file par piste, deux têtes) prend sa
# propre arène glibc, et la mémoire libérée par l'une ne sert pas aux autres. Avant tout fil.
try:
    import ctypes as _ct
    _ct.CDLL("libc.so.6").mallopt(-8, 2)   # M_ARENA_MAX
except Exception:
    pass

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst, GLib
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
# Genlock PTP : cale la PHASE de sortie sur la grille epoch (frontières de trame alignées sur le
# PTP). L'horloge du pipeline devient REALTIME (= CLOCK_REALTIME, disciplinée par phc2sys depuis le
# PHC de la NIC) et le base_time est épinglé sur un point de grille. Les deux appsink partagent
# cette horloge → A/V restent calés entre eux ET genlockés. phase_ms = décalage de phase optionnel.
# Désactivable (free-run en phase, fréquence locale) — _as_bool n'est pas encore défini ici.
# Le mode HÉRITÉ (genlock off : cadence par l'appsink, sync=true) est RETIRÉ en 0.24.0 : jamais
# réglable depuis l'interface, il dupliquait les deux feeders et n'aurait pas suivi le routage
# multi-pistes. Une config qui le demande encore est signalée au démarrage, pas suivie.
_gl = CONFIG.get("genlock", True)
_GENLOCK_OFF_ASKED = not (_gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on"))
GENLOCK = True
GENLOCK_PHASE_MS = float(CONFIG.get("genlock_phase_ms") or 0.0)   # SANS EFFET depuis 0.25.1 (cf. _genlock_snap retiré) : la phase est celle de la grille TAI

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
# Format vidéo GStreamer correspondant au plan shm (planar YUV, LE pour 10/12 bits).
_GST_VFMT = {{
    ("420", 1): "I420", ("422", 1): "Y42B", ("444", 1): "Y444",
    ("420", 2): "I420_12LE" if BIT_DEPTH >= 12 else "I420_10LE",
    ("422", 2): "I422_12LE" if BIT_DEPTH >= 12 else "I422_10LE",
    ("444", 2): "Y444_12LE" if BIT_DEPTH >= 12 else "Y444_10LE",
}}.get((CHROMA, _BPS), "Y42B")
# Colorimétrie de SORTIE : celle que le flowDef annonce (bobimxl.Writer, colorspace="BT709" par
# défaut, que ce lecteur ne surcharge pas). Imposée au décodage pour que l'annonce soit VRAIE : un
# décodeur qui ne déclare pas sa matrice laissait videoconvert choisir seul. Si un jour le format
# du projet porte une matrice, c'est ICI qu'elle se dérive — et elle doit aller AUSSI au Writer.
_GST_COLORIMETRY = "bt709"
UV_W = WIDTH // _CW
UV_H = HEIGHT // _CH
Y_SIZE        = WIDTH * HEIGHT * _BPS
UV_SIZE       = UV_W * UV_H * _BPS
V_FRAME_SIZE  = Y_SIZE + 2 * UV_SIZE
# (ex-shm_video_ring/V_RING_SIZE/V_HEADER_SIZE/V_TOTAL_SIZE : dimensionnaient un ancien shm
# maison ; la sortie vidéo passe par bobimxl (MXL) — profondeur gérée par domaine, cf.
# réglage de nœud mxl_history_ms. Retiré 2026-08-09, constante morte.)

# ENTRELACÉ NATIF (modèle SDK MXL) : un GRAIN = 1 CHAMP. Le player décode des TRAMES (GStreamer en
# interlace-mode=interleaved → champs tissés, JAMAIS désentrelacés) puis éclate chaque trame en 2
# CHAMPS (top=lignes paires, bottom=impaires en tff ; inversé en bff) écrits en grains-champs aux
# index CHAMP (2·trame, 2·trame+1) via un Writer DÉCLARÉ entrelacé → la chaîne reste champ-natif.
# Le balayage de sortie suit la config `scan` (progressif par défaut, inchangé).
SCAN = str(CONFIG.get("scan") or "progressive")
INTERLACED  = SCAN.startswith("interlaced")
FIELD_ORDER = "bff" if SCAN == "interlaced_bff" else "tff"
_PLANES = [(Y_SIZE, WIDTH * _BPS), (UV_SIZE, UV_W * _BPS), (UV_SIZE, UV_W * _BPS)]

def _write_field(vw, src, parity):
    """Copie le champ `parity` (0 = lignes paires, 1 = impaires) d'une TRAME planar `src` (numpy
    uint8) DIRECTEMENT dans la vue du grain-champ `vw` : une copie strided par plan, rien d'autre.
    L'ancien éclatement (`tobytes` + concaténation + `bytes()` + recopie dans le grain, soit quatre
    passes sur 8 Mo) coûtait 42-45 ms par trame en 1080i 10 bits — plus que la période de 40 ms :
    la sortie entrelacée tombait à 12,5 i/s (mesuré au banc le 2026-10-10)."""
    off = doff = 0
    for (psz, rb) in _PLANES:
        rows = psz // rb
        frows = (rows - parity + 1) // 2
        dst = vw[doff:doff + frows * rb]
        if dst.size == frows * rb:
            dst.reshape(frows, rb)[:] = src[off:off + psz].reshape(rows, rb)[parity::2]
        off += psz; doff += frows * rb


A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_SPMS        = A_SAMPLE_RATE // 1000                  # samples per ms per channel (48)
A_CHUNK_SIZE  = A_SPMS * A_CHANNELS * 3                # 1152 (1 ms s24be 8ch)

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
# (ex-shm_audio_ring/A_RING_SIZE/A_HEADER_SIZE/A_TOTAL_SIZE : dimensionnaient un ancien shm
# maison audio ; retiré 2026-08-09, constante morte — A_CHUNK_SIZE reste utile ailleurs.)

inst = bobimxl.Instance()   # domaine MXL ($MXL_DOMAIN ou /dev/shm/mxl) — sortie vidéo
VIDEO_SHM = HOSTNAME
AUDIO_SHM = HOSTNAME + "_audio"

# ─── ANC / timecode (ST 2110-40, format identique au receiver MTL : mtl_rx.c) ────
# Slot = [u32 meta_num][u32 udw_fill] + meta_num × anc_meta_rec(8×u16) + udw_fill octets.
# Header shm 64 o = [u64 index][u64 write_ts][u64 media_ts]. Ring 8 (= défaut data du sender TX).
ANC_HDR   = 64
ANC_RING  = 8
ANC_SLOT  = 8192
ANC_TOTAL = ANC_HDR + ANC_RING * ANC_SLOT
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

# ── MODE TRANCHE (chantier latence sous-trame, cf. patch mxl-planar-slices) ─────────────────
# slice_mode=true → la trame de sortie (déjà COMPLÈTE : décodée par GStreamer, ou image de
# pause/gel/noir) est émise PAR BANDES avec commit progressif (validSlices=1..N, pattern delay
# _emit_frame_sliced) → l'aval slice-aware démarre sur la 1ʳᵉ bande au lieu d'attendre la
# trame. TOUS les chemins d'émission (lecture, pause/gel, noir, boucle, legacy) passent par
# _write_video → un seul point à trancher, commit FINAL garanti (try/finally). Le contrat
# genlock/index et le pacing NE CHANGENT PAS (seul le commit du grain est progressif).
# Éligibilité : sortie PROGRESSIVE + hauteur divisible (algo delay _out_slice_h) ;
# entrelacé/psf → repli whole-frame. slice_mode absent/False → octet-identique.
SLICE_MODE  = _as_bool(CONFIG.get("slice_mode"), default=False)
SLICE_LINES = max(1, int(CONFIG.get("slice_lines") or 36))
_SLICE_TARGET = max(1, 1080 // SLICE_LINES)

def _out_slice_h(oh, ch=1):
    """MODE TRANCHE — slice_height de la sortie (même algo que delay/pyramide) : le plus petit
    diviseur sh de oh avec sh ≥ max(1, oh // _SLICE_TARGET), MULTIPLE de ch (lignes chroma
    entières par bande). Aucun diviseur raisonnable (sh > oh//2) → 0 = inéligible."""
    lo = max(1, oh // _SLICE_TARGET)
    for sh in range(lo, oh // 2 + 1):
        if oh % sh == 0 and sh % ch == 0:
            return sh
    return 0

V_SLICE_H = _out_slice_h(HEIGHT, _CH) if (SLICE_MODE and not INTERLACED) else 0
_V_TOTAL_SLICES = (HEIGHT // V_SLICE_H) if V_SLICE_H else 1
# kwargs Writer : le flowDef porte slice_height quand éligible, sinon inchangé (historique).
_SLICE_KW = {{"slice_height": V_SLICE_H}} if V_SLICE_H else {{}}
_Y_ROW  = WIDTH * _BPS
_UV_ROW = UV_W * _BPS
if SLICE_MODE:
    log("slice_mode %s : sortie %s %s" % ("actif" if V_SLICE_H else "INÉLIGIBLE", HOSTNAME,
        ("tranchée par %d lignes (%d tranches)" % (V_SLICE_H, _V_TOTAL_SLICES)) if V_SLICE_H
        else "(%s) → chemin historique"
        % ("entrelacé" if INTERLACED else "hauteur %d sans diviseur" % HEIGHT)), "info")

def _copy_band(dst, src, a, b):
    """MODE TRANCHE — copie IDENTITÉ des lignes image [a, b) sur les 3 plans (Y|Cb|Cr) du
    payload planar, en OCTETS plats. `b` est toujours un multiple de V_SLICE_H (lui-même
    multiple de _CH) → lignes chroma entières. Renvoie b."""
    if b <= a:
        return a
    dst[a * _Y_ROW:b * _Y_ROW] = src[a * _Y_ROW:b * _Y_ROW]
    ca = a // _CH; cb = b // _CH
    if cb > ca:
        o1 = Y_SIZE; o2 = Y_SIZE + UV_SIZE
        dst[o1 + ca * _UV_ROW:o1 + cb * _UV_ROW] = src[o1 + ca * _UV_ROW:o1 + cb * _UV_ROW]
        dst[o2 + ca * _UV_ROW:o2 + cb * _UV_ROW] = src[o2 + ca * _UV_ROW:o2 + cb * _UV_ROW]
    return b

def _emit_grain_sliced(w, gi, vw, data):
    """MODE TRANCHE — émet une trame déjà COMPLÈTE dans un grain OUVERT, par bandes + commit
    progressif (validSlices=1..N, quasi gratuit). Commit FINAL garanti par le finally (un
    grain laissé partiel ne serait jamais lisible) — y compris sur les chemins pause/gel/noir."""
    try:
        src = np.frombuffer(data, dtype=np.uint8)
        if src.size < V_FRAME_SIZE:
            n = min(src.size, len(vw))
            vw[:n] = src[:n]           # frame courte (défensif) : copie pleine, pas de bandes
            return
        a = 0
        for k in range(1, _V_TOTAL_SLICES + 1):
            a = _copy_band(vw, src, a, min(HEIGHT, k * V_SLICE_H))
            if k < _V_TOTAL_SLICES:
                w.commit(gi, valid_slices=k)   # réveille l'aval à chaque bande
    finally:
        w.commit(gi, valid_slices=None)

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
                    "route": _parse_route(CONFIG.get("audio_route"))}},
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
# Moteur GStreamer courant (remplace les ex-process ffmpeg). gen suit state["gen"].
# atracks : pistes audio décodées du clip courant, dans l'ordre du fichier — [{{sink, ch}}].
engine = {{"pipeline": None, "vsink": None, "atracks": [], "gen": -1, "playing": False}}
engine_lock = threading.Lock()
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

bus_error = threading.Event()
def _handle_sigbus(signum, frame):
    bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)


# `.mxf` manquait jusqu'en 0.24.1 : LE conteneur broadcast (AVC-Intra, XAVC, DNxHD, IMX…) était
# lisible par chemin mais n'apparaissait jamais dans le navigateur de fichiers du lecteur.
MEDIA_EXTS = (".mxf", ".mov", ".mp4", ".mkv", ".avi", ".ts", ".mts", ".m2ts", ".m4v", ".webm",
              ".mpg", ".mpeg", ".m2v", ".gxf", ".dv",
              ".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg")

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
            state["_ant_frames"] = 0; _native_antenna_reset()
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

def _to_uri(path):
    """Chemin local OU URL → URI GStreamer (file://… pour un chemin local)."""
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://") or path.startswith("file://"):
        return path
    return Gst.filename_to_uri(path)


# ─── shm producers ───────────────────────────────────────────────────────────
def _write_video(w, frame_bytes, fbase, ts=None):
    """Écrit une trame dans le flux vidéo MXL (Writer). Progressif : 1 grain = 1 trame (index TAI en
    genlock ou compteur libre). ENTRELACÉ : la trame est éclatée en 2 grains-champs écrits aux index
    CHAMP explicites (2·fbase, 2·fbase+1) — `fbase` = index de TRAME sur la grille (genlock : kf TAI ;
    libre : compteur) → champs alignés sur la grille champ, parité correcte (pair = 1er champ)."""
    try:
        if INTERLACED:
            # 1er champ = lignes paires en tff, impaires en bff ; le 2nd champ prend l'autre parité.
            src = np.frombuffer(frame_bytes, dtype=np.uint8)
            first = 1 if FIELD_ORDER == "bff" else 0
            for fi, par in ((2 * fbase, first), (2 * fbase + 1, 1 - first)):
                _i, gi, vw = w.open_grain(index=fi)
                _write_field(vw, src, par)
                w.commit(gi)
        # PROGRESSIF : l'index est `fbase`, déjà alloué par la boucle (`next_index`). Un
        # `open_grain()` SANS index en rappelait un second — la tête avançait de deux créneaux par
        # trame et la sortie tombait à la MOITIÉ de la cadence (12,5 i/s en 1080p25, mesuré au
        # banc le 2026-10-10), sans qu'aucun compteur ne s'en émeuve.
        elif V_SLICE_H:
            # MODE TRANCHE : émission par bandes de la trame déjà complète (commit progressif).
            _i, gi, vw = w.open_grain(index=fbase)
            _emit_grain_sliced(w, gi, vw, frame_bytes)
        else:
            _i, gi, vw = w.open_grain(index=fbase)
            bobimxl.blit(vw, np.frombuffer(frame_bytes, dtype=np.uint8))
            w.commit(gi)
    except Exception:
        pass

# Migration MXL Phase 3 : la sortie audio n'est plus un ring shm s24be mais un FLUX MXL de samples
# float32 (bobimxl.AudioWriter). Le décodage GStreamer reste en S24BE (caps inchangées) ; on convertit
# en float32 normalisé [-1,1] juste avant l'écriture. index TAI en genlock (grille 48 kHz), libre sinon.
A_FULL32 = float(2 ** 23)                                  # pleine échelle 24 bits
SILENCE_ARR = (_np.zeros((A_SPMS, A_CHANNELS), dtype=_np.float32) if _np is not None else None)

def _open_audio_writer():
    return bobimxl.AudioWriter(inst, AUDIO_SHM, channels=A_CHANNELS, sample_rate=A_SAMPLE_RATE)

def _emit_audio(aw, arr_i32):
    """Écrit un bloc audio dans le flux MXL. `arr_i32` = int32 (n,8) déjà gainé, ou None = silence."""
    if aw is None:
        return
    f = SILENCE_ARR if (arr_i32 is None or _np is None) else (arr_i32.astype(_np.float32) / A_FULL32)
    try:
        aw.write(f)
    except Exception:
        pass


# ─── timecode : encodage ATC (SMPTE 12M / RP 188) dans un slot ANC shm ───────
def _frames_to_tc(total):
    """frames @FPS → (h, m, s, f), non-drop (df=0)."""
    total = max(0, int(total))
    f = total % FPS
    secs = total // FPS
    return (secs // 3600) % 24, (secs // 60) % 60, secs % 60, f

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


def _atc_slot(h, m, s, fr, df=0):
    """Construit le grain ANC portant un paquet ATC (DID 0x60 SDID 0x60), au format NORMATIF
    RFC 8331 (interopérable — cf. docs/reference/MXL_INTEROP.md ; l'ancien format maison provoquait une perte
    silencieuse chez un tiers). Le flowDef annonce `bobi_anc_format: rfc8331` → les
    consommateurs (multiview/recorder) aiguillent seuls via bobimxl.anc_unpack."""
    udw = bobimxl.anc_atc_encode(h, m, s, fr, drop_frame=bool(df))
    paquets = [{{"did": 0x60, "sdid": 0x60, "line": 9, "hori": 0xFFF, "udw": udw}}]
    # ★ DANS LE MÊME GRAIN QUE LE TIMECODE, et pas dans un flux à part. Un vrai flux 2110-40
    # transporte plusieurs types de paquets ; en mettre deux ici donne au scope de quoi
    # exercer son INVENTAIRE en plus de son décodage — ce qu'un flux à paquet unique ne
    # permettrait pas de vérifier.
    op = _op47_paquet()
    if op is not None:
        paquets.append(op)
    return bobimxl.anc_pack_rfc8331(paquets)

def _write_anc(w, slot_bytes, index):
    """Écrit un grain ANC (data MXL, video/smpte291) — payload RFC 8331 (cf. _atc_slot) — à
    l'index de TRAME `index`, celui de la trame vidéo qu'il accompagne."""
    try:
        _i, gi, dv = w.open_grain(index=index)
        src = np.asarray(slot_bytes, dtype=np.uint8)
        n = min(src.size, dv.size)
        dv[:n] = src[:n]
        w.commit(gi)
    except Exception:
        pass

def _probe_tc(path):
    """TC embarqué de départ du média (tag 'timecode' piste ou conteneur) → frames @FPS. 0 sinon."""
    if not path:
        return 0
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "default=nw=1:nk=1",
             "-show_entries", "stream_tags=timecode:format_tags=timecode", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        lines = [l.strip() for l in out.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
        return _tc_str_to_frames(lines[0]) if lines else 0
    except Exception:
        return 0

def _antenna_down_seconds_locked(pos):
    """Secondes restantes pour le décompte antenne (appelé sous state_lock). Cible : fin de
    playlist ou prochain item marqué pause. Hors playlist : restant du clip courant (→ out/durée)."""
    pl = state["playlist"]; idx = state["pl_index"]
    if not pl or idx < 0:
        d = _dur_cached(_resolve_path(state["file"]))
        end = state["out_point"] or d
        return max(0.0, end - pos) if end else 0.0
    target = state["antenna_tc"].get("target") or "playlist_end"
    cur = pl[idx] if 0 <= idx < len(pl) else None
    cur_dur = _dur_cached(_resolve_path(cur["file"])) if cur else 0.0
    cur_end = (cur.get("out") if cur and cur.get("out") else cur_dur)
    rem = max(0.0, cur_end - pos) if cur_end else 0.0
    if target == "next_pause" and cur and cur.get("pause"):
        return rem
    for j in range(idx + 1, len(pl)):
        it = pl[j]
        d = _dur_cached(_resolve_path(it["file"]))
        seg = (it.get("out") or d) - (it.get("in") or 0.0)
        rem += max(0.0, seg)
        if target == "next_pause" and it.get("pause"):
            break
    return rem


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
def _decode_s24be(buf, nch=A_CHANNELS):
    """bytes s24be entrelacés `nch` canaux -> numpy int32 (n, nch). None si numpy absent."""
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
    ch = vals.size // nch
    if ch == 0:
        return None
    return vals[:ch * nch].reshape(ch, nch)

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


# ─── moteur GStreamer ─────────────────────────────────────────────────────────
def _teardown():
    """Arrête et libère le pipeline courant."""
    with engine_lock:
        p = engine["pipeline"]
        engine["pipeline"] = None; engine["vsink"] = None; engine["atracks"] = []
        engine["playing"] = False
    if p is not None:
        try: p.set_state(Gst.State.NULL)
        except Exception: pass

# Avance de décodage vidéo : ~0,5 s dans la file du feeder + ~0,25 s dans l'appsink. Assez pour
# absorber la gigue d'un décodeur sur disque local ; borné, parce que chaque trame 1080 10 bits
# 4:2:2 pèse 8 Mo et que la file tenait jusqu'ici 6 s (≈ 1,6 Gio à 50 i/s).
_VQ_MAX = max(8, FPS // 2)
_VSINK_MAX = max(4, FPS // 4)

def _build_pipeline(uri):
    """uridecodebin → appsink vidéo (YUV au format shm) + UN appsink audio PAR PISTE (S24BE, canaux
    de la piste conservés). Les pads sont branchés à leur apparition (`pad-added`), pas par deux
    branches fixes `dec.` : celles-ci ne prenaient qu'une piste audio, et un clip SANS audio
    laissait la branche audio en attente de préroll — le lecteur ne démarrait jamais.
    Essence non exploitée (2e vidéo, données) → fakesink, pour qu'aucun pad ne reste non lié.
    Média SANS vidéo → la branche vidéo est retirée (`no-more-pads`), sinon même blocage.

    appsink sync=false : décodage EN AVANCE ; la cadence de sortie appartient à la boucle-grille
    genlockée du video_feeder, l'audio suit l'horloge de présentation partagée (verrou media_ts).

    Balayage : on n'IMPOSE PAS `interlace-mode` — un MPEG-2 sort en `mixed`, que videoconvert ne
    sait pas convertir en `interleaved` : la négociation échouait (« Internal data stream error »,
    mesuré 2026-10-10). Aucun désentrelaceur dans la chaîne : les trames restent tissées, le
    lecteur les éclate ensuite en grains-champs. Colorimétrie IMPOSÉE : un décodeur qui ne déclare
    pas sa matrice (`2:0:0:0`) laisserait videoconvert choisir seul."""
    vcaps = ("video/x-raw,format=%s,width=%d,height=%d,framerate=%d/%d,pixel-aspect-ratio=1/1,"
             "colorimetry=%s" % (_GST_VFMT, WIDTH, HEIGHT, FPS_NUM, FPS_DEN, _GST_COLORIMETRY))
    pipeline = Gst.Pipeline.new("player")
    dec = Gst.ElementFactory.make("uridecodebin", "dec")
    dec.set_property("uri", uri)          # set_property : sûr pour les chemins à espaces
    dec.connect("deep-element-added", _cap_decoder_threads)
    pipeline.add(dec)
    vbin = Gst.parse_bin_from_description(
        "queue max-size-time=300000000 ! %s ! videorate ! %s ! "
        "appsink name=vsink sync=false max-buffers=%d drop=false" % (_vconvert(), vcaps, _VSINK_MAX), True)
    pipeline.add(vbin)
    ctx = {{"pipeline": pipeline, "vsink": vbin.get_by_name("vsink"), "vbin": vbin,
            "video": False, "tracks": [], "ignored": []}}
    lock = threading.Lock()

    def _on_pad(_dec, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st0 = caps.get_structure(0) if (caps and caps.get_size()) else None
        kind = st0.get_name() if st0 else ""
        with lock:
            try:
                if kind.startswith("video/") and not ctx["video"]:
                    ctx["video"] = True
                    pad.link(vbin.get_static_pad("sink"))
                    return
                if kind.startswith("audio/"):
                    ok, nch = st0.get_int("channels")
                    nch = nch if (ok and nch > 0) else 2
                    abin = Gst.parse_bin_from_description(
                        "queue max-size-time=300000000 ! audioconvert ! audioresample ! "
                        "audio/x-raw,format=S24BE,rate=%d,channels=%d,layout=interleaved ! "
                        "appsink name=asink sync=false max-buffers=256 drop=false"
                        % (A_SAMPLE_RATE, nch), True)
                    pipeline.add(abin)
                    abin.sync_state_with_parent()
                    pad.link(abin.get_static_pad("sink"))
                    ctx["tracks"].append({{"sink": abin.get_by_name("asink"), "ch": nch}})
                    return
                fs = Gst.ElementFactory.make("fakesink", None)
                fs.set_property("sync", False); fs.set_property("async", False)
                pipeline.add(fs); fs.sync_state_with_parent()
                pad.link(fs.get_static_pad("sink"))
                ctx["ignored"].append(kind or "?")
            except Exception as e:
                _log_engine("pad %s (%s) non branché : %s" % (pad.get_name(), kind, e))

    def _no_more_pads(_dec):
        with lock:
            if ctx["video"] or ctx["vbin"] is None:
                return
            vb = ctx["vbin"]; ctx["vbin"] = None; ctx["vsink"] = None
        try:
            vb.set_state(Gst.State.NULL); pipeline.remove(vb)
        except Exception as e:
            _log_engine("retrait branche vidéo (média sans vidéo) : %s" % e)

    dec.connect("pad-added", _on_pad)
    dec.connect("no-more-pads", _no_more_pads)
    # Horloge pipeline = REALTIME. Sans effet sur la sortie (appsinks sync=false, cadence = grille
    # du video_feeder) ; gardée pour que les éléments qui datent (logs, QoS) parlent l'heure du nœud.
    try:
        clk = Gst.SystemClock.obtain()
        clk.set_property("clock-type", Gst.ClockType.REALTIME)
        pipeline.use_clock(clk)
    except Exception as e:
        _log_engine("genlock clock setup failed: %s" % e)
    return ctx


# `_genlock_snap` (recalage du base_time du pipeline sur la grille) est RETIRÉ en 0.25.1. Il
# datait des appsinks sync=true, quand l'horloge du pipeline cadençait la sortie. Depuis que la
# sortie est cadencée par la boucle-grille (appsinks sync=false), l'horloge du pipeline ne règle
# plus RIEN — et le recalage commençait par `get_state(1 s)` DANS le thread de sortie : à chaque
# Play, la sortie restait figée ~1 s (50 créneaux manqués à 50 i/s, parfois pas de reprise sous
# 3 s ; mesuré au banc le 2026-10-10).

def _seek_segment(pipeline, rate, start_s, stop_s):
    """Seek FLUSH+ACCURATE : démarre à start_s, borne à stop_s (out_point) si défini, applique
    la vitesse `rate`. Appelé après préroll (PAUSED)."""
    start = int(max(0.0, start_s) * Gst.SECOND)
    if stop_s and stop_s > start_s:
        stop_type = Gst.SeekType.SET; stop = int(stop_s * Gst.SECOND)
    else:
        stop_type = Gst.SeekType.NONE; stop = 0
    flags = Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE
    try:
        pipeline.seek(float(rate), Gst.Format.TIME, flags,
                      Gst.SeekType.SET, start, stop_type, stop)
    except Exception as e:
        _log_engine("seek failed: %s" % e)

def restart():
    """(Re)construit le pipeline GStreamer depuis l'état courant et incrémente la génération."""
    if NATIVE:
        return _native_restart()
    with state_lock:
        f, loop, seek, speed = state["file"], state["loop"], state["seek"], state["speed"]
        ip, op = state["in_point"], state["out_point"]
        is_playlist = (state["pl_index"] >= 0 and bool(state["playlist"]))
        state["gen"] += 1
        gen = state["gen"]
        state["_base"] = float(seek or 0.0)
        paused = state["paused"]
    _teardown()
    uri = _to_uri(_resolve_path(f))
    if not uri:
        engine["gen"] = gen
        with metrics_lock:
            metrics["eof"] = False; metrics["position"] = float(seek or 0.0)
        return
    try:
        ctx = _build_pipeline(uri)
        pipeline = ctx["pipeline"]
    except Exception as e:
        _log_engine("build failed: %s" % e)
        engine["gen"] = gen
        return
    # Préroll (PAUSED) puis seek (start/out/rate) puis lecture (ou reste PAUSED si demandé).
    pipeline.set_state(Gst.State.PAUSED)
    pipeline.get_state(2 * Gst.SECOND)   # attend le préroll (timeout 2 s)
    # sous-clip : borne de fin = out (relatif au média) ; pas de borne en playlist sans out.
    stop_s = op if (op is not None and (ip is None or op > (ip or 0))) else None
    _seek_segment(pipeline, _norm_speed(speed), float(seek or 0.0), stop_s)
    with engine_lock:
        # vsink lu APRÈS le préroll : `no-more-pads` a pu retirer la branche (média sans vidéo).
        engine["pipeline"] = pipeline; engine["vsink"] = ctx["vsink"]
        engine["atracks"] = ctx["tracks"]       # même liste : une piste tardive y apparaît
        engine["gen"] = gen; engine["playing"] = not paused
    if not paused:
        pipeline.set_state(Gst.State.PLAYING)
    with metrics_lock:
        metrics["eof"] = False
        metrics["position"] = float(seek or 0.0)
    _update_source_format(f)
    # TC embarqué de départ du clip (pour la sortie ANC TC clip) ; 0 = free-run.
    tcf = _probe_tc(_resolve_path(f))
    with state_lock:
        state["_clip_tc"] = tcf
    _tr = [t["ch"] for t in ctx["tracks"]]
    with metrics_lock:
        metrics["audio_tracks"] = _tr
        metrics["has_video"] = ctx["vsink"] is not None
    log("player restart gen=%d file=%r loop=%s seek=%s speed=%s · audio : %d piste(s) %s → %d canaux "
        "source%s%s" % (gen, f, loop, seek, speed, len(_tr), "+".join(str(x) for x in _tr) or "-",
                        sum(_tr), "" if ctx["vsink"] is not None else " · SANS vidéo",
                        (" · ignoré : " + ", ".join(ctx["ignored"])) if ctx["ignored"] else ""), "info")


def _rewind():
    """Boucle sur le MÊME média : seek FLUSH au point de départ courant (state['seek']) dans le
    pipeline en place, nouvelle génération (les feeders vident leurs files et se ré-ancrent).
    False si pas de pipeline ou seek refusé → l'appelant reconstruit."""
    with engine_lock:
        p = engine["pipeline"]
    if p is None:
        return False
    with state_lock:
        seek, speed = float(state["seek"] or 0.0), state["speed"]
        ip, op = state["in_point"], state["out_point"]
        state["gen"] += 1
        gen = state["gen"]
        state["_base"] = seek
    stop_s = op if (op is not None and (ip is None or op > (ip or 0))) else None
    start = int(max(0.0, seek) * Gst.SECOND)
    stop_type, stop = (Gst.SeekType.SET, int(stop_s * Gst.SECOND)) if (stop_s and stop_s > seek) \
        else (Gst.SeekType.NONE, 0)
    try:
        ok = p.seek(float(_norm_speed(speed)), Gst.Format.TIME,
                    Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                    Gst.SeekType.SET, start, stop_type, stop)
    except Exception as e:
        _log_engine("rewind seek failed: %s" % e); ok = False
    if not ok:
        return False
    with engine_lock:
        engine["gen"] = gen
    with metrics_lock:
        metrics["eof"] = False; metrics["position"] = seek
    log("boucle gen=%d : retour à %.2f s (seek, sans reconstruire)" % (gen, seek), "debug")
    return True


def _set_playing(want):
    """Passe le pipeline en PLAYING quand on (re)joue — et ne le met JAMAIS en pause.

    La pause est tenue par la boucle-grille (même image répétée, horloge de présentation coupée) ;
    le décodeur, lui, s'arrête de lui-même par contre-pression dès que les files sont pleines, et
    repart quand on les vide. Mettre le pipeline en PAUSED provoquait un INTERBLOCAGE de préroll :
    chaque sink doit recevoir un tampon pour atteindre PAUSED, or la file vidéo pleine bloquait le
    démuxeur, qui ne pouvait plus nourrir les sinks audio — état figé en « playing → paused
    (async) », plus aucune trame, et chaque Play suivant restait sans effet (mesuré au banc le
    2026-10-10 : seule la 1re reprise « marchait », le temps de vider les 24 trames d'avance)."""
    if not want:
        return
    with engine_lock:
        p = engine["pipeline"]
        if p is None or engine["playing"]:
            return
        engine["playing"] = True
    try:
        p.set_state(Gst.State.PLAYING)
    except Exception:
        pass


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
    if action == "rewind":
        # Même fichier : on revient au point In DANS le pipeline existant. Le reconstruire coûtait
        # ~1 s d'image tenue à chaque tour (mesuré sur un clip de 5,9 s à 16 pistes) — un clip
        # court bouclé se figeait à chaque boucle. Repli sur la reconstruction si le seek échoue.
        if not _rewind():
            restart()
    elif action == "restart":
        restart()
    # freeze : ne rien faire (le feeder tient la dernière image, paused implicite)
    # black  : le feeder écrit une image noire (flag lu via metrics["eof"] + end_action)


# ─── feeders ──────────────────────────────────────────────────────────────────
EMPTY_FRAME = _BLACK_B * (WIDTH * HEIGHT) + _NEUT_B * (2 * UV_W * UV_H)
SILENCE     = bytes(A_CHUNK_SIZE)
_PULL_TIMEOUT = int(0.2 * Gst.SECOND)   # try-pull-sample timeout (ns)

def _sample_bytes(sample, expect):
    """Octets bruts d'un buffer appsink, attendus de taille `expect`. None si indispo ; ''
    (chaîne vide) si taille inattendue (padding/stride) → signalé, frame ignorée."""
    buf = sample.get_buffer()
    ok, info = buf.map(Gst.MapFlags.READ)
    if not ok:
        return None
    try:
        if expect and info.size != expect:
            return ""        # taille inattendue (résolution non alignée / stride) → skip
        return bytes(info.data)
    finally:
        buf.unmap(info)

def _sample_pos_s(sample):
    """Position média (s) depuis le PTS du buffer (segment-relatif). None si invalide."""
    try:
        pts = sample.get_buffer().pts
        if pts is not None and pts != Gst.CLOCK_TIME_NONE:
            return pts / float(Gst.SECOND)
    except Exception:
        pass
    return None


# ─── Horloge de présentation partagée (verrou A/V déterministe par media_ts) ──────
# Modèle unique média↔grille : media_time(G) = m0 + speed*(G - g0), G = instant de grille
# (CLOCK_REALTIME ns, disciplinée PTP). Le video_feeder (maître) pose l'ancre ; l'audio_feeder
# (esclave) lit media_time(G) pour présenter l'échantillon du même instant média que la vidéo
# → A/V calé par construction, indépendant des rafales du décodeur.
_PERIOD_NS = (1_000_000_000 * FPS_DEN) // FPS_NUM  # période NOMINALE ns (catch-up/tolérances)
# Grille PTP RATIONNELLE (exacte pour cadences fractionnaires NTSC) : trame k à l'instant epoch
# round(k * 1e9 * den/num) ns (arithmétique entière). _grid_k = index de trame à un instant ns.
clk_lock = threading.Lock()
_clk = {{"g0": None, "m0": 0.0, "speed": 1.0, "active": False}}

def _clk_set(g0_ns, m0_s, speed):
    with clk_lock:
        _clk["g0"] = g0_ns; _clk["m0"] = float(m0_s); _clk["speed"] = float(speed); _clk["active"] = True

def _clk_off():
    with clk_lock:
        _clk["active"] = False

def _clk_media_time(g_ns):
    """Position média (s) pour l'instant de grille g_ns, ou None si l'horloge n'est pas active."""
    with clk_lock:
        if not _clk["active"] or _clk["g0"] is None:
            return None
        return _clk["m0"] + _clk["speed"] * ((g_ns - _clk["g0"]) / 1e9)

def _grid_now_ns():
    """Instant courant sur l'horloge de GRILLE — CLOCK_TAI, via bobimxl.

    Lisait CLOCK_REALTIME, qui vaut l'UTC sur un nœud correctement synchronisé : la cadence et les
    index se retrouvaient 37 s à côté de la grille de tous les autres producteurs. Vidéo ET audio
    passent par ici : les faire basculer séparément désynchroniserait l'A/V de tout l'offset."""
    return bobimxl.now_tai()

def _grid_sleep_until(deadline_ns):
    """Dort jusqu'à l'instant de grille absolu deadline_ns (CLOCK_REALTIME). time.sleep est relatif
    mais on recalcule le reste depuis l'horloge réelle à chaque tick → la grille absolue tient (pas
    de dérive ; la gigue d'un tick est corrigée au suivant)."""
    dt = (deadline_ns - _grid_now_ns()) / 1e9
    if dt > 0:
        time.sleep(dt)

def video_feeder():
    """MAÎTRE genlock : boucle cadencée sur la GRILLE PTP (CLOCK_REALTIME) qui écrit EXACTEMENT une
    trame par tick dans TOUS les états (lecture/pause/freeze/chargement/clip-change) → signal continu,
    jamais de rupture ni de saut de phase. write_ts = instant de grille. L'appsink (sync=false) décode
    en avance ; on consomme par PTS selon l'horloge de présentation partagée (verrou A/V media_ts).
    """
    shm = bobimxl.Writer(inst, VIDEO_SHM, WIDTH, HEIGHT, CHROMA, BIT_DEPTH, FPS_NUM, FPS_DEN,
                         interlace=SCAN,   # genlock : index TAI sur la grille
                         **_SLICE_KW)
    try:
        anc = _open_anc_writers()
    except Exception as e:
        anc = None; log("flux ANC (TC) indisponibles : %s" % e, "warning")
    idx = 1
    last_frame = EMPTY_FRAME
    vq = collections.deque()                 # (pts_s, bytes) trames décodées en avance
    cur_gen = -1
    g0 = None                                # ancre grille (ns) ; None = à (ré)ancrer
    m0 = 0.0; cur_pos = 0.0; anchored_speed = 1.0
    pending_m0 = 0.0                         # origine média à utiliser au prochain ancrage
    period = _PERIOD_NS                       # période nominale (métriques/catch-up)
    win_cnt = 0; win_t0 = _grid_now_ns(); win_max_gap = 0; last_w = win_t0
    win_fresh = 0                            # trames NEUVES montrées dans la fenêtre (≠ écritures)
    # Créneaux de grille MANQUÉS, comptés par l'écrivain lui-même (écart d'index entre deux
    # trames) : un tour de boucle qui déborde ne se voit sur aucun autre compteur. Cumulé, publié
    # sur :8080 et /state (`slots_missed`).
    last_kf = None; missed = 0
    while True:
        if bus_error.is_set():
            bus_error.clear()
            try: shm.close()
            except Exception: pass
            time.sleep(1)
            shm = bobimxl.Writer(inst, VIDEO_SHM, WIDTH, HEIGHT, CHROMA, BIT_DEPTH,
                                 FPS_NUM, FPS_DEN, interlace=SCAN,
                                 **_SLICE_KW)
            for _w in (anc or ()):
                try: _w.close()
                except Exception: pass
            try: anc = _open_anc_writers()
            except Exception: anc = None
        # Coordonnée ET échéance viennent du point unique (bobimxl). `lookahead=1` et JAMAIS plus
        # pour le motif « allouer puis dormir jusqu'à l'échéance » : on consomme l'avance EN
        # DORMANT, donc chaque tour repart d'une grille déjà avancée de L — la cadence est DIVISÉE
        # par L. Avec 2, ce lecteur sortait 12,5 i/s en 1080p25 et 8,3 en 1080i25 (tour qui
        # déborde d'un créneau de plus), mesuré au banc le 2026-10-10 ; même défaut qu'avsync et
        # stills, corrigés le 2026-08-02. Le rattrapage d'un creux d'ordonnancement est inclus.
        kf = shm.next_index(lookahead=1)
        if last_kf is not None and kf > last_kf + 1:
            missed += kf - last_kf - 1
            with metrics_lock: metrics["slots_missed"] = missed
        last_kf = kf
        G = shm.index_time_ns(kf)
        _grid_sleep_until(G)
        if engine["gen"] != cur_gen:          # (re)spawn → ré-ancrage depuis le seek
            cur_gen = engine["gen"]
            vq.clear(); g0 = None
            with state_lock: pending_m0 = float(state.get("_base") or 0.0)
            cur_pos = pending_m0
        with state_lock:
            paused = state["paused"]; speed = float(state["speed"]); ea = state["end_action"]
            cue = state.get("cue")
        _set_playing(not paused)
        vsink = engine["vsink"]
        # Tire les trames décodées dans vq JUSQU'À _VQ_MAX, jamais au-delà : la contre-pression
        # remonte au décodeur (appsink drop=false → il se bloque). Avant 0.24.1 on vidait tout et
        # l'on jetait la plus ANCIENNE trame au-delà de 4 s d'avance — c'est-à-dire la PROCHAINE à
        # afficher : un décodeur rapide (DNxHD, fichier local) remplissait la file en quelques
        # secondes, puis l'image saccadait pendant que le compteur affichait la cadence pleine
        # (il compte les écritures, pas les trames neuves). Et la mémoire frôlait la limite du
        # conteneur : 1,95 Gio sur 2 en 1080p50 (mesuré 2026-10-10).
        if vsink is not None and not paused:
            while len(vq) < _VQ_MAX:
                s = vsink.emit("try-pull-sample", 0)
                if s is None: break
                b = _sample_bytes(s, V_FRAME_SIZE)
                if b is None: continue
                if b == "":
                    with metrics_lock:
                        metrics["format_warning"] = ("Frame ≠ taille attendue %d (résolution non "
                                                     "alignée ?)" % V_FRAME_SIZE)
                    continue
                p = _sample_pos_s(s)
                vq.append((p if p is not None else cur_pos, b))
        # changement de vitesse → ré-ancrer proprement depuis la position courante
        if g0 is not None and abs(speed - anchored_speed) > 1e-3:
            g0 = None; pending_m0 = cur_pos
        active = False
        if not paused and vsink is not None:
            if g0 is None and vq:             # (ré)ancrage dès qu'une trame est décodée
                m0 = pending_m0; g0 = G; anchored_speed = speed; _clk_set(g0, m0, speed)
            if g0 is not None:
                active = True
                mt = m0 + speed * ((G - g0) / 1e9)
                while vq and vq[0][0] <= mt + 1e-9:
                    _, last_frame = vq.popleft(); win_fresh += 1
                cur_pos = mt
                if not vq:                    # plus de trame due → fin de flux ?
                    eos = False
                    try: eos = bool(vsink.get_property("eos"))
                    except Exception: eos = False
                    if eos: _handle_eof(cur_gen)
        if active:
            frame = last_frame
            if cue:
                with state_lock:
                    state["cue"] = False; state["paused"] = True
        else:
            # pause / freeze / chargement / no-media : image stable ; horloge audio inactive ;
            # ré-ancrer depuis la position courante à la reprise.
            g0 = None; pending_m0 = cur_pos; _clk_off()
            with metrics_lock: eof = metrics["eof"]
            frame = EMPTY_FRAME if (ea == "black" and (eof or last_frame is EMPTY_FRAME)) else last_frame
        _write_video(shm, frame, kf, ts=G); idx += 1   # entrelacé : base champ = index TAI de trame
        _write_tc(anc, kf, active, cur_pos)
        # métriques (fenêtre ~1 s sur la grille)
        gap = G - last_w; last_w = G
        if gap > win_max_gap: win_max_gap = gap
        win_cnt += 1
        with metrics_lock:
            metrics["playing"] = active
            metrics["frame_index"] = idx
            metrics["position"] = round(cur_pos, 2)
            if not active: metrics["fps"] = 0.0
            if G - win_t0 >= 1_000_000_000:
                metrics["fps"] = round(win_cnt * 1e9 / (G - win_t0), 1) if active else 0.0
                # `fps` compte les ÉCRITURES (une par créneau, toujours) ; `fresh_fps` les images
                # qui AVANCENT. En lecture à vitesse 1, les deux doivent coïncider : un écart = des
                # trames répétées (décodeur en retard, file qui jetait…), invisible sur `fps` seul.
                metrics["fresh_fps"] = round(win_fresh * 1e9 / (G - win_t0), 1) if active else 0.0
                metrics["video_max_gap_ms"] = round(win_max_gap / 1e6, 1)
        if G - win_t0 >= 1_000_000_000:
            win_cnt = 0; win_t0 = G; win_max_gap = 0; win_fresh = 0


def audio_feeder():
    """ESCLAVE genlock : écrit un bloc de 1 ms par tick de GRILLE PTP, en continu dans tous les
    états (silence si rien à jouer). Pour l'instant de grille G, chaque PISTE est lue à la position
    média media_time(G) dans son propre ring PCM indexé par temps média ; les canaux des pistes,
    mis bout à bout, forment les canaux SOURCE, puis le ROUTAGE choisit lequel va sur chaque canal
    de sortie. Toutes les pistes d'un même instant média sortent au même tick que la vidéo de cet
    instant : calage A/V et calage INTER-PISTES par construction. Vitesse ≠ 1 : silence."""
    aw = _open_audio_writer()
    peak = [0.0] * A_CHANNELS
    last_vu = _grid_now_ns()
    FULL = float(2 ** 23)
    rings = []                                # par piste : {{buf, base, ch}}
    cur_gen = -1
    achunk_ns = 1_000_000                     # 1 ms
    next_deadline = ((_grid_now_ns() // achunk_ns) + 2) * achunk_ns
    while True:
        if bus_error.is_set():
            time.sleep(0.2)
            next_deadline = ((_grid_now_ns() // achunk_ns) + 2) * achunk_ns
        _grid_sleep_until(next_deadline)
        G = next_deadline
        if engine["gen"] != cur_gen:
            cur_gen = engine["gen"]; rings = []
        tracks = list(engine.get("atracks") or [])
        while len(rings) < len(tracks):
            rings.append({{"buf": bytearray(), "base": None, "ch": tracks[len(rings)]["ch"]}})
        with state_lock:
            paused = state["paused"]; speed = float(state["speed"])
            route = list(state["audio"]["route"])
        if not paused:
            for t, r in zip(tracks, rings):
                while True:
                    smp = t["sink"].emit("try-pull-sample", 0)
                    if smp is None: break
                    raw = _sample_bytes(smp, 0)
                    if not raw: continue
                    if r["base"] is None:
                        p = _sample_pos_s(smp)
                        r["base"] = p if p is not None else 0.0
                    r["buf"].extend(raw)
        out_arr = None                            # None = silence
        mt = _clk_media_time(G)
        if mt is not None and rings and _np is not None and abs(speed - 1.0) <= 1e-3:
            srcs = []; any_ok = False
            for r in rings:
                fb = r["ch"] * 3
                arr = None
                if r["base"] is not None:
                    bo = int(round((mt - r["base"]) * A_SAMPLE_RATE)) * fb
                    if 0 <= bo and bo + A_SPMS * fb <= len(r["buf"]):
                        arr = _decode_s24be(bytes(r["buf"][bo:bo + A_SPMS * fb]), r["ch"])
                    margin = A_SAMPLE_RATE // 2 * fb      # garde ~0,5 s derrière la lecture
                    if bo > margin:
                        drop = bo - margin
                        del r["buf"][:drop]; r["base"] += (drop // fb) / float(A_SAMPLE_RATE)
                if arr is None or arr.shape[0] != A_SPMS:
                    arr = _np.zeros((A_SPMS, r["ch"]), dtype=_np.int32)
                else:
                    any_ok = True
                srcs.append(arr)
            if any_ok:
                src = _np.concatenate(srcs, axis=1)       # (A_SPMS, N canaux source)
                out = _np.zeros((A_SPMS, A_CHANNELS), dtype=_np.int64)
                for o, sidx in enumerate(route[:A_CHANNELS]):
                    if 1 <= sidx <= src.shape[1]:
                        out[:, o] = src[:, sidx - 1]
                factors = _audio_factors()
                if any(abs(g - 1.0) > 1e-3 for g in factors):
                    out = (out.astype("float64") * _np.array(factors)).astype("int64")
                mx = _np.abs(out).max(axis=0)
                for c in range(A_CHANNELS):
                    v = float(mx[c]) / FULL
                    if v > peak[c]: peak[c] = v
                out_arr = out
        _emit_audio(aw, out_arr)
        if G - last_vu >= 80_000_000:             # VU ~12 Hz avec peak-hold décroissant
            with metrics_lock:
                metrics["levels"] = [round(x, 4) for x in peak]
            peak = [x * 0.6 for x in peak]; last_vu = G
        next_deadline += achunk_ns
        nown = _grid_now_ns()
        if next_deadline < nown - achunk_ns:
            next_deadline = ((nown // achunk_ns) + 1) * achunk_ns


# ─── MOTEUR NATIF (élément GStreamer bobiplayout, cf. docs/chantiers/PLAYER_NATIF.md) ──────────
# Activé par `engine = native` (repli automatique sur le moteur Python si l'élément manque).
# Le chemin temps réel n'est plus en Python : un pipeline PERMANENT porte l'élément bobiplayout,
# qui sort vidéo / audio / ANC sur la grille TAI. Ici on ne fait que le PILOTER :
# - chaque chargement = une TÊTE de lecture (uridecodebin + conversions) branchée sur ses pads
#   video_<tête> / audio_<tête>_<n>, mise à l'antenne puis retirée quand une autre la remplace ;
# - la boucle et l'enchaînement de playlist sont PRÉPARÉS : la tête suivante est armée
#   (`next-deck`) pendant que l'active joue, et l'élément bascule à la trame près ; l'état du
#   player suit la bascule (_native_on_switch) ;
# - un fil de synchronisation recopie l'état du player vers l'élément (pause, cue, vitesse,
#   audio, TC antenne, OP-47) et ses compteurs vers les métriques.
_engine_cfg = str(CONFIG.get("engine") or "python").strip().lower()
NATIVE = _engine_cfg == "native" and Gst.ElementFactory.find("bobiplayout") is not None
if _engine_cfg == "native" and not NATIVE:
    log("engine=native demandé mais l'élément bobiplayout est absent de l'image : moteur Python", "warning")

_nat = {{"pipe": None, "po": None, "decks": {{}}, "active": "", "armed": None, "seq": 0, "restarting": 0,
        "eos_deck": None, "sig": None, "lock": threading.Lock()}}
_NAT_VCAPS = ("video/x-raw,format=%s,width=%d,height=%d,framerate=%d/%d,pixel-aspect-ratio=1/1,"
              "colorimetry=bt709" % (_GST_VFMT, WIDTH, HEIGHT, FPS_NUM, FPS_DEN))


# File de trames décodées PAR TÊTE dans l'élément, bornée en OCTETS et pas seulement en trames.
# Une demi-seconde est confortable en HD (25 × 4 Mo), ruineuse en UHD (25 × 16,6 Mo = 415 Mo par
# tête, deux têtes) : mesuré 2026-10-11, un player UHD atteignait sa limite de 2 Go et le
# décodeur AVC 4:2:2 n'y sortait plus une image. Plancher de 6 trames : la gigue d'un décodeur.
_NAT_QUEUE_BYTES = 128 << 20


def _native_queue_frames():
    samples = WIDTH * HEIGHT * {{"420": 1.5, "422": 2.0, "444": 3.0}}.get(CHROMA, 2.0)
    frame = samples * (2 if BIT_DEPTH > 8 else 1)
    return int(max(6, min(max(4, FPS_NUM // max(1, FPS_DEN) // 2), _NAT_QUEUE_BYTES // frame)))


def _native_start():
    """Pipeline permanent + élément + fil de synchronisation. Une fois, au démarrage."""
    pipe = Gst.Pipeline.new("playout")
    po = Gst.ElementFactory.make("bobiplayout", "po")
    po.set_property("domain", bobimxl.DEFAULT_DOMAIN)
    # Mêmes NOMS de flux que le moteur Python : un consommateur ne voit aucune différence.
    po.set_property("video-flow-def", bobimxl.build_flow_def(
        VIDEO_SHM, WIDTH, HEIGHT, CHROMA, BIT_DEPTH, FPS_NUM, FPS_DEN, interlace=SCAN))
    po.set_property("audio-flow-def", bobimxl.build_audio_flow_def(AUDIO_SHM, A_CHANNELS, A_SAMPLE_RATE))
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
        _log_engine("%s (%s) : %s" % ("ERREUR" if msg.type == Gst.MessageType.ERROR else "avert.", src, err.message))
        log("gstreamer %s [%s] : %s" % ("erreur" if msg.type == Gst.MessageType.ERROR else "avertissement",
                                         src, err.message), "warning")


def _native_add_deck(uri, seek, rate, stop_s):
    """Crée une tête : uridecodebin → branches vers les pads de l'élément, puis seek si besoin.
    Renvoie son nom, ou None si le fichier ne donne rien en 8 s. Bloquant : à appeler hors du
    fil de synchronisation (et hors des verrous)."""
    po, pipe = _nat["po"], _nat["pipe"]
    with _nat["lock"]:
        _nat["seq"] += 1
        name = "D%d" % _nat["seq"]
    dec = Gst.ElementFactory.make("uridecodebin", "dec_" + name)
    dec.set_property("uri", uri)
    dec.connect("deep-element-added", _cap_decoder_threads)
    info = {{"dec": dec, "bins": [], "pads": [], "video": False, "na": 0, "ready": threading.Event(),
            "vsrc": None, "built": threading.Event()}}
    _nat["decks"][name] = info

    def _on_pad(_d, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st0 = caps.get_structure(0) if caps and caps.get_size() else None
        kind = st0.get_name() if st0 else ""
        try:
            if kind.startswith("video/") and not info["video"]:
                info["video"] = True
                b = Gst.parse_bin_from_description(
                    "queue max-size-time=300000000 ! %s ! videorate ! "
                    "capsfilter caps=\"%s\"" % (_vconvert(), _NAT_VCAPS), True)
                sp = po.request_pad_simple("video_" + name)
                info["vsrc"] = b
            elif kind.startswith("audio/"):
                ok, ch = st0.get_int("channels")
                b = Gst.parse_bin_from_description(
                    "queue max-size-time=300000000 ! audioconvert ! audioresample ! capsfilter caps="
                    "\"audio/x-raw,format=F32LE,rate=%d,layout=interleaved,channels=%d\"" % (
                        A_SAMPLE_RATE, ch if ok and ch > 0 else 2), True)
                sp = po.request_pad_simple("audio_%s_%d" % (name, info["na"]))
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
    info["hids"] = [dec.connect("pad-added", _on_pad),
                    dec.connect("no-more-pads", lambda _d: info["ready"].set())]
    pipe.add(dec)
    dec.sync_state_with_parent()
    ok = info["ready"].wait(8.0)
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
        if not info["vsrc"].get_static_pad("src").send_event(ev):
            _log_engine("tête %s : seek refusé (%.2f s)" % (name, seek))
    return name


def _native_remove_deck(name):
    info = _nat["decks"].pop(name, None)
    if not info:
        return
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
    for sp in info["pads"]:
        try: po.release_request_pad(sp)
        except Exception: pass
    for e in [info["dec"]] + info["bins"]:
        try: e.set_state(Gst.State.NULL)
        except Exception: pass
    for e in [info["dec"]] + info["bins"]:
        try: pipe.remove(e)
        except Exception: pass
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


def _native_drop_others(keep):
    """Retire toutes les têtes sauf `keep` (en tâche de fond : un passage à NULL peut durer)."""
    for n in list(_nat["decks"]):
        if n not in keep:
            threading.Thread(target=_native_remove_deck, args=(n,), daemon=True).start()


def _native_deck_meta(name, path, in_s, out_s, idx):
    """TC embarqué, fin du clip et durée après (décompte antenne) → l'élément."""
    tcf = _probe_tc(path)
    d = _dur_cached(path)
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
    _nat["armed"] = None
    _nat["sig"] = None
    po.set_property("next-deck", "")
    # Pendant la préparation de la nouvelle tête, le fil de synchronisation ne touche ni à la pause
    # ni au cue : sinon il les appliquait à l'ANCIENNE tête (un pas à pas avançait d'une seule
    # image, sur l'ancienne, et la nouvelle restait en pause sans montrer la sienne).
    _nat["restarting"] += 1
    try:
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
    po.set_property("active-deck", name)
    _nat["active"] = name
    _nat["eos_deck"] = None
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
    while True:
        time.sleep(0.01)
        with state_lock:
            paused, cue, speed = state["paused"], state.get("cue"), float(state["speed"])
            ea = state["end_action"]
            au = state["audio"]
            route = ",".join(str(int(x)) for x in au.get("route") or [])
            gains = ",".join("%.3f" % float(x) for x in au.get("gain") or [])
            mute = ",".join("1" if x else "0" for x in au.get("mute") or [])
            solo = ",".join("1" if x else "0" for x in au.get("solo") or [])
            amode = state["antenna_tc"].get("mode") or "up"
        with metrics_lock:
            eof = metrics.get("eof", False)
        _set("audio-route", route); _set("audio-gains", gains)
        _set("audio-mute", mute); _set("audio-solo", solo)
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
        if po.get_property("eos") and _nat["active"] and _nat["eos_deck"] != _nat["active"] \
                and _nat["armed"] is None:
            _nat["eos_deck"] = _nat["active"]
            threading.Thread(target=_handle_eof, args=(engine["gen"],), daemon=True).start()
        # Armement : la tête suivante se prépare pendant que l'active joue.
        if _nat["active"] and not arming[0] and not _nat["restarting"] and abs(speed - 1.0) < 1e-6:
            if _nat["armed"] is not None and _predict_sig() != _nat["sig"]:
                stale = _nat["armed"]["name"]; _nat["armed"] = None; _nat["sig"] = None
                po.set_property("next-deck", "")
                threading.Thread(target=_native_remove_deck, args=(stale,), daemon=True).start()
            if _nat["armed"] is None and _nat["sig"] != _predict_sig():
                arming[0] = True
                def _job():
                    try: _native_arm()
                    finally: arming[0] = False
                threading.Thread(target=_job, daemon=True).start()


def _native_antenna_reset():
    if NATIVE and _nat["po"] is not None:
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


def _open_anc_writers():
    w0 = bobimxl.Writer(inst, ANC0_SHM, 0, 0, flow_def=bobimxl.build_data_flow_def(ANC0_SHM, FPS_NUM, FPS_DEN))
    w1 = bobimxl.Writer(inst, ANC1_SHM, 0, 0, flow_def=bobimxl.build_data_flow_def(ANC1_SHM, FPS_NUM, FPS_DEN))
    return w0, w1


def _write_tc(anc, kf, active, pos):
    """Les deux flux ANC (2110-40) de la trame kf, écrits PAR LA BOUCLE VIDÉO au même index et au
    même tick que la trame : anc_1 = TC clip (TC embarqué + position de LA trame affichée, sinon
    free-run depuis 0) ; anc_2 = TC Antenne (ascendant : trames jouées ; décompte : restant jusqu'à
    la fin de playlist ou la prochaine pause).
    Jusqu'en 0.24.1 un thread à part les cadençait sur `time.time()` et les indexait par son
    propre `open_grain()` : ses index dérivaient de la grille de la vidéo, il relisait la position
    publiée avec un retard variable, et son compteur antenne s'incrémentait par tour de SA boucle —
    un retard ou une rafale faussait le TC. Ici le TC décrit exactement l'image qu'il accompagne."""
    if anc is None:
        return
    with state_lock:
        base = int(state.get("_clip_tc") or 0)
        mode = state["antenna_tc"].get("mode") or "up"
        if active and mode == "up":
            state["_ant_frames"] = int(state.get("_ant_frames") or 0) + 1
        ant_up = int(state.get("_ant_frames") or 0)
        down_s = _antenna_down_seconds_locked(pos) if mode == "down" else 0.0
    h, m, s_, fr = _frames_to_tc(base + int(round(pos * FPS)))
    _write_anc(anc[0], _atc_slot(h, m, s_, fr), kf)
    h, m, s_, fr = _frames_to_tc(ant_up if mode == "up" else int(round(down_s * FPS)))
    _write_anc(anc[1], _atc_slot(h, m, s_, fr), kf)


# ─── scrub thumbnail (binaire JPEG via le proxy plugin) ───────────────────────
def _thumbnail(f, t):
    """1 vignette JPEG 160x90 à l'instant t (s) du média via ffmpeg. None si échec."""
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
                "audio_sources": _audio_sources(),
                "audio_source_count": len(_audio_sources()),   # condition de macro (« clip à 16 pistes »)
                "audio_tracks": m.get("audio_tracks", []), "has_video": m.get("has_video", True),
                "antenna_tc": s["antenna_tc"],
                "levels": m.get("levels", [0.0]*A_CHANNELS),
                "source": m.get("source"),
                "output": {{"width": WIDTH, "height": HEIGHT, "fps": FPS, "scan": SCAN}},
                "format_warning": m.get("format_warning", ""),
                "video_max_gap_ms": m.get("video_max_gap_ms", 0.0),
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
                state["_ant_frames"] = 0; _native_antenna_reset()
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
if NATIVE:
    _native_start()
else:
    _supervised(video_feeder)
    _supervised(audio_feeder)

if state["playlist"]:
    threading.Thread(target=_probe_playlist_durations, daemon=True).start()

if (state["file"] or "").strip():
    restart()

while True:
    time.sleep(1)
