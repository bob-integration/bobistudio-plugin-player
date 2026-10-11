# Player

Player broadcast : lit un fichier ou une playlist depuis `/mnt/media` et le produit dans le pipeline MXL (shm vidéo + audio 8 canaux). Transport pro : timecode interpolé, timeline scrubbable, vitesse variable, marques In/Out, rundown.

## Charger un fichier

Depuis **Médias → Player** : choisir un fichier dans la liste ou saisir un chemin, puis cliquer **Charger**. Le player démarre la lecture immédiatement.

## Lire un fichier en cours d'enregistrement

Un fichier écrit par un recorder en mode **Lisible pendant l'enregistrement** (MOV ou MXF) se charge comme un autre ; il est marqué **●** dans la liste. Le player le lit en différé : arrivé au bout de ce qui est écrit, il attend la suite au lieu de s'arrêter. Le badge **● REC −x s** donne le retard sur l'enregistrement.

- **DIRECT** (ou **⏭ Fin**) reprend la lecture 3 s derrière ce qui est écrit (action de macro `chase_live`, option `behind`).
- Seek, pause, vitesse, marques : comme sur un fichier clos, dans la partie déjà écrite.
- Quand le recorder clôt le fichier, sa fin devient une fin de clip normale (action de fin habituelle). Si le recorder s'arrête sans clore (panne), la lecture se termine après 15 s sans données (« ● REC — plus de données »).

Un clip **Avid** du recorder se charge par son fichier `_v1.mxf` (ses pistes audio `_aN` sont ouvertes avec lui), en cours d'enregistrement comme une fois clos — image média 0.24.

Nécessite l'image média 0.22 sur le nœud ; sans elle, le fichier se lit seulement jusqu'à ce qui était écrit au chargement (un avertissement le dit).

## Serveur réseau

Sous le choix de fichier, la ligne **Serveur réseau** parcourt les partages accordés au projet, un dossier à la fois. Choisir un fichier puis **Charger** (ou **+ Playlist**) le **copie d'abord** sur le stockage du nœud, dans « Copies réseau », puis le lit : on ne lit jamais l'antenne directement sur le réseau. La progression s'affiche à côté ; une copie déjà faite et identique est réutilisée.

## Playlist (rundown)

Ajouter des clips à la playlist via le bouton **+ Playlist** ou depuis le plugin **Stockage** (bouton « Ajouter à la playlist »). Navigation dans le rundown : Plgoto, Plnext, Plprev.

Actions par clip :
- Double-clic : cue (pause sur la 1ère image)
- Clic + play : lecture directe
- Marques In/Out par clip

Chaque entrée de playlist porte, en plus du fichier : ses propres marques **In/Out**, une case
**boucle** (reboucle ce clip sur son point In au lieu d'enchaîner sur le suivant) et une case
**pause** (fige sur la dernière image du clip à la fin, sans avancer — utile pour marquer un point
d'arrêt du rundown avant reprise manuelle).

**Enchaînement automatique** (`pl_auto`, activé par défaut) : à la fin d'un clip, le player passe
seul au suivant. Désactiver `pl_auto` laisse le clip figé en fin de lecture (avance manuelle
uniquement, via Plnext ou double-clic). **Boucle de playlist** (`pl_loop`) : revient au premier clip
après le dernier au lieu de s'arrêter/geler.

## Marques In/Out et boucle de plage

**In** et **Out** posent des points sur le clip en cours (sans argument = position courante).
**Effacer les marques** les retire. Avec les deux marques posées, **boucler la plage** (`/rangeloop`)
reboucle indéfiniment entre In et Out — utile pour caler un plan en attente. Sans marque Out (ou hors
playlist), la boucle simple (`loop`) reboucle le clip entier depuis son point In (ou 0).

## Vitesse et saut image par image

**Vitesse** (0,25× à 4×, réglage `speed`, pilotable à chaud et par macro) : change la cadence de
lecture, redémarre la lecture à la position courante. **Pas image par image** (`/step`) : avance ou
recule d'un nombre de trames donné et fige sur la nouvelle image (même mécanisme que le cue).

## Timecode

Le TC affiché est **interpolé à 60fps** entre les polls serveur (100ms). La timeline glisse en continu. Survoler la timeline affiche le TC correspondant sans modifier la position de lecture.

Deux flux ANC 2110-40 sont produits en sortie (câblables comme n'importe quelle source data) :
- `<hostname>_anc_0` — **TC clip** : timecode embarqué du fichier en cours, aligné sur la position de
  lecture ; en l'absence de TC embarqué, compteur libre depuis 0.
- `<hostname>_anc_1` — **TC Antenne** : timecode de rundown, distinct du TC clip. Réglable
  (`/antennatc`) :
  - **mode** `up` (ascendant, trames jouées depuis le début — ou depuis le dernier reset) ou `down`
    (décompte).
  - **cible** `playlist_end` (le décompte vise la fin de la playlist) ou `next_pause` (vise le
    prochain clip marqué **pause** dans le rundown — pratique pour annoncer un compte à rebours
    jusqu'au prochain point d'arrêt, pas jusqu'à la fin du conducteur).
  - `reset` remet le compteur ascendant à zéro (début de playlist).

## Projet / Stockage

Si le conteneur est associé à un projet, une bannière indique le projet. Les fichiers proviennent du dossier `/mnt/media` scopé au projet.

## Envoyer vers la playlist depuis le Stockage

Dans **Médias → Stockage** : cocher un ou plusieurs fichiers vidéo, puis cliquer **Ajouter à la playlist →** et choisir le player cible.

## Audio

8 sorties antenne, VU-mètres par sortie, gain/mute/solo par sortie à chaud (`/audio`). Le gain va de
0 (coupé) à ×4 (+12 dB).

- **Routage** : sous chaque vu-mètre, le canal du clip que reçoit la sortie. « Routage… » ouvre la
  matrice : une ligne par sortie, une colonne par canal du clip.
- **M (mute)** coupe la sortie à l'antenne.
- **Monitoring** : un flux d'écoute à part (`<hostname>_monitor`, 2 canaux) que le monitoring WebRTC
  écoute. Par défaut il reçoit les canaux 1 et 2 du clip ; les deux lignes « monitoring G/D » de la
  matrice en choisissent d'autres. Il ne change rien à l'antenne.
- **S (solo)** est une écoute, comme sur une console : il ne coupe RIEN à l'antenne. Tant qu'un S est
  allumé, le monitoring entend les sorties en solo, telles qu'elles partent (après routage, gain et
  mute) : une sortie sur les deux côtés, deux sorties en gauche/droite, plus de deux mélangées. Sans S,
  le monitoring revient aux lignes de la matrice. (Image média ≥ 0.27 ; avant, S coupait les autres
  sorties à l'antenne, et le player ne le transmet plus à un élément aussi ancien.)

## Sortie

- **Genlock** (activé par défaut) : la sortie est calée sur la grille PTP — plusieurs players démarrés indépendamment restent en phase avec le reste de la chaîne. Un décalage de phase est réglable (`genlock_phase_ms`).
- **Sortie entrelacée native** (optionnelle, réglage `scan`) : le player peut produire un flux entrelacé (1080i…) sans désentrelacement — les fichiers sont lus tels quels et émis champ par champ.
- **Fin de clip** (`end_action`, réglage `/endaction`, appliqué quand la playlist est épuisée sans
  boucle, ou hors mode playlist) : `freeze` (gel sur la dernière image, défaut), `black` (image
  noire) ou `loop` (reboucle depuis le point In). La valeur `next` est acceptée mais se comporte
  aujourd'hui comme `freeze` (gel sur la dernière image) — il n'y a par définition plus de clip
  suivant à ce point.

## Journal (diagnostic)

`log_level` (défaut « Événements ») : les événements marquants (chargement de fichier, fin de clip,
reconnexion, repli sur un chemin dégradé) sont toujours écrits ; passer en « Détaillé » ajoute un
journal par trame — à n'activer que le temps d'un diagnostic, le journal Docker n'est pas roté.
Réglable à chaud (`/log_level`, sans redéploiement) ou en persistant (config_schema, survit au
redéploiement).

## Mode tranche (latence réduite)

La sortie vidéo peut être publiée **bande par bande** au lieu d'attendre l'image complète (mode tranche MXL) : l'aval en mode tranche (multiview, sortie 2110…) démarre son traitement dès la première bande.

- **Opt-in** : paramètre `slice_mode` au déploiement (désactivé par défaut — comportement inchangé).
- Sortie progressive uniquement ; en entrelacé, le chemin classique s'applique.

## Notes

- Les durées des clips sont sondées par ffprobe à la mise en playlist
- Formats supportés : mp4, mkv, mov, mxf, avi, ts, m2ts, et URL http(s)
