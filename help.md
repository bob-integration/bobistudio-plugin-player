# Player

Player broadcast : lit un fichier ou une playlist depuis `/mnt/media` et le produit dans le pipeline MXL (shm vidéo + audio 8 canaux). Transport pro : timecode interpolé, timeline scrubbable, vitesse variable, marques In/Out, rundown.

## Charger un média

Depuis la bibliothèque (en bas de la page ; sélection au clic sur la ligne, Ctrl / Maj, clic droit, bins et recherche avancée : voir l'article « Base des médias » de l'Aide) : **double-clic**, bouton **Charger**, ou **glisser** la ligne sur le player. Le média est chargé **calé sur sa première image** ; **Lecture** le met à l'antenne.

**Règle d'antenne** : si le player est **en lecture**, rien n'est coupé — le média glissé (ou chargé) devient le **suivant** : inséré après le clip courant en playlist, ou affiché « Suivant : … » hors playlist (bouton **Annuler**), et il prend l'antenne à la fin du clip courant, sans trou. À l'arrêt, en pause ou au cue, il est chargé directement.

Le bouton **Infos…** de la fiche du média chargé déplie son **chemin complet** et le champ de chargement par **chemin ou adresse** (`sous-dossier/clip.mp4`, `http(s)://…`) avec **Charger** et **+ Playlist** ; pour un média de la base, **Fiche complète…** ouvre sa fiche.

Plusieurs médias **sélectionnés** puis glissés ensemble (ou **+ Playlist** sur la sélection) sont **ajoutés à la playlist** — c'est le seul geste qui en crée une.

Un média sans copie sur ce nœud est d'abord **rapatrié** (copie vérifiée par la base des médias).

## Lire un fichier en cours d'enregistrement

Un fichier écrit par un recorder en mode **Lisible pendant l'enregistrement** (MOV ou MXF) se charge comme un autre ; il est marqué **●** dans la liste. Le player le lit en différé : arrivé au bout de ce qui est écrit, il attend la suite au lieu de s'arrêter. Le badge **● REC −x s** donne le retard sur l'enregistrement.

- **DIRECT** (ou **⏭ Fin**) reprend la lecture 3 s derrière ce qui est écrit (action de macro `chase_live`, option `behind`).
- Seek, pause, vitesse, marques : comme sur un fichier clos, dans la partie déjà écrite.
- Quand le recorder clôt le fichier, sa fin devient une fin de clip normale (action de fin habituelle). Si le recorder s'arrête sans clore (panne), la lecture se termine après 15 s sans données (« ● REC — plus de données »).

Un clip **Avid** du recorder se charge par son fichier `_v1.mxf` (ses pistes audio `_aN` sont ouvertes avec lui), en cours d'enregistrement comme une fois clos — image média 0.24.

Nécessite l'image média 0.22 sur le nœud ; sans elle, le fichier se lit seulement jusqu'à ce qui était écrit au chargement (un avertissement le dit).

## Proxys

Le player lit toujours l'**original**. Le proxy de lecture d'un média (copie légère faite pour être vue dans le navigateur, depuis la fiche Infos) n'est jamais envoyé à l'antenne.

## Serveur réseau

L'onglet **Serveur réseau** de la bibliothèque parcourt les partages accordés au projet. Un fichier de partage s'**importe dans la base des médias** (copie vérifiée sur le nœud) avant d'être lu : on ne lit jamais l'antenne sur le réseau. L'ancienne « copie réseau » faite par le player lui-même (dossier « Copies réseau ») est retirée depuis 0.39.0.

## Playlist (rundown)

Le nom affiché (playlist, « Suivant : », média chargé) est celui de la **fiche** du média dans la base, pas le nom de fichier : celui-ci porte le **code du média** à la fin (`clip__3f9a1c.mov`, voir la base des médias), visible en infobulle et dans la fiche Infos → Emplacements. Quand plusieurs médias portent le même nom, le projet (à défaut le nœud et le dossier) s'affiche en petit à côté.

**Une entrée désigne le MÉDIA** (son identité dans la base des médias), pas un chemin : à son chargement, le player prend la copie présente sur son nœud, où qu'elle soit rangée. La playlist survit donc au déplacement d'un fichier et à l'import du projet sur un autre serveur. Une ligne dont le média n'a pas de copie ici affiche **rapatriement…** (la console demande la copie) ou **hors ligne** (clic : réessayer) ; l'enchaînement automatique la **saute**. Pendant la copie, la ligne (et la ligne « Suivant : ») montre une barre fine et **« 43 % · 1:20 restantes »** — le temps restant vient du débit mesuré, plafonné par le réglage de débit des copies entre nœuds — puis **vérification…** pendant le contrôle d'empreinte ; la ligne redevient normale dès que le player voit la copie. En cas d'échec : **échec — réessayer**, la raison dans l'infobulle, clic pour relancer. Deux demandes pour la même copie (deux players du même nœud, la bibliothèque) suivent la même tâche. Les anciennes playlists par chemin sont reprises en douceur : un fichier connu de la base devient son identité, un chemin inconnu reste un chemin.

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

## Lecture A/B/C… (groupe de lecture)

Plusieurs players ordinaires peuvent être réunis en **groupe de lecture** (page **Médias → Lecture A/B**) : sorties **A, B, C…** sur **une seule playlist**, répartie tour à tour. Pendant qu'une sortie est à l'antenne, les autres attendent, calées sur la première image de l'élément qui leur revient.

- **Play** d'une sortie lance l'élément déjà cué ; **Cue** l'arrête et la recue sur l'élément qui lui revient. **Suivant** = Play de la sortie qui attend le suivant — depuis le gros bouton, une macro, ou le mélangeur (option du groupe).
- La sortie précédente n'est **libérée** (arrêtée, recuée) qu'**après** avoir constaté que la nouvelle lecture tourne. Par défaut à la main (**Libérer (Cue)**) ; en option, automatiquement quand le mélangeur n'utilise plus son entrée **et** que sa tranche de console est fermée — sinon la raison s'affiche.
- **Drop**, **Skip**, **▲ ▼** et **Aller à** recalculent la répartition : seules les sorties en attente rechargent, jamais celle à l'antenne.
- Un Play qui ne démarre pas en 3 s est **signalé** (bandeau + alerte) : l'antenne reste sur la sortie précédente.

La console d'un player membre affiche « Sortie B du groupe … » : pilotez-la depuis le groupe.

## Lecture synchrone

Un player peut aussi être un **canal** d'une **lecture synchrone** (page **Médias → Lecture synchrone**) : plusieurs players lisent **ensemble**, à l'image près, chacun son clip de la ligne. C'est alors le **groupe** qui le pilote : il prépare ses clips à l'avance et lui envoie chaque commande pour un instant commun.

- Un geste de transport fait **sur le player lui-même** (Play, Pause, recherche, chargement…, depuis sa console ou ses macros) le **fait sortir** de la lecture synchrone : il est repris en main, et le groupe le signale (« repris en main » + alerte).
- La console d'un player membre affiche « Canal A de la lecture synchrone … » : pilotez-le depuis le groupe.

## Marques In/Out et boucle de plage

**In** et **Out** posent des points sur le clip en cours (sans argument = position courante).
**Effacer les marques** les retire. Avec les deux marques posées, **boucler la plage** (`/rangeloop`)
reboucle indéfiniment entre In et Out — utile pour caler un plan en attente. Sans marque Out (ou hors
playlist), la boucle simple (`loop`) reboucle le clip entier depuis son point In (ou 0).

## Touches de pupitre : les bascules

Une touche de pupitre n'a qu'un geste. **Lecture/Pause** met en pause un player qui lit et relance un player en pause ; **Boucle (bascule)** active ou désactive la boucle du clip. Chaque touche s'allume selon l'état réel (Lecture/Pause : allumée pendant la lecture) ; sur une touche MACRO de l'ATEM, son nom finit par ON ou OFF. Les actions séparées (Lecture, Pause, Régler la boucle) restent pour les macros et la console.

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
- **Clip pas au format de la sortie** : un clip dont la résolution, la cadence ou le balayage diffère de la sortie du player est signalé par un **⚠** — sur sa ligne de playlist, dans la bibliothèque ouverte depuis le player (« format ≠ sortie », le détail au survol) et par une fenêtre au chargement (« Charger quand même » / « Annuler »). Le player le convertit à la volée, au processeur, sans garantie : une cadence non multiple de la sortie (29,97 ou 24 i/s vers 50) est répétée de façon irrégulière, un clip entrelacé n'est pas désentrelacé, et un fichier très lourd à décoder (4K, AV1) peut décrocher — image saccadée, son abandonné. Pour une lecture sûre, convertir le clip au format de la sortie avec le Transcoder. Le bouton **« Compatibles seulement »** de la bibliothèque masque les médias signalés.
- **Versions d'un média** : un média peut avoir des versions transcodées, sous la même fiche que l'original. Le player **lit automatiquement la version au format de sa sortie** si elle existe (l'original d'abord s'il l'est déjà), sinon l'original. Ce qui est lu est dit en clair à côté du nom du média chargé (« original » ou « version hd1080p50 »), et sur la ligne de playlist (« ↳ version hd1080p50 ») ; la colonne Compatibilité de la bibliothèque l'indique aussi.
- **Transcoder au format du player** (menu d'un média signalé, clic droit ou ⋯) : crée, à partir de l'original, la version au format de la sortie (XDCAM HD422 en 1080 ou 720p, ProRes 422 sinon), nommée d'après le format (« hd1080p50 »). Le travail part à la ferme de transcodage ; la version apparaît dans la fiche du média quand elle est prête, et le player la prend d'elle-même.

## Sortie OSD

Un flux vidéo **supplémentaire** (`<player>_osd`, dernier port de sortie) : la vidéo du player avec les informations **incrustées à l'image près** — nom du clip (ou titre de la fiche), temps écoulé, temps **restant** (orange ≤ 30 s, rouge ≤ 10 s, seuils réglables), TC du clip s'il en porte un, barre de progression avec points In/Out, position dans la playlist (« 3 / 12 »), clip suivant, reste de la playlist, état (lecture, pause, cue, boucle, fin), niveaux des sorties audio routées, cadre d'état coloré.

- **Désactivée par défaut**. Dans la colonne du player, la ligne **Sorties** indique l'état de l'OSD et de la sortie key ; **Réglages…** ouvre la fenêtre **Sorties**, où l'on active l'OSD à chaud, choisit la définition, les éléments et les préréglages. Désactivée = **aucun** rendu et **aucun** flux (le flux est retiré, pas laissé figé).
- **Témoin de boucle** : un petit « BOUCLE » (« LOOP » en anglais) dans le coin haut-droit, affiché **seulement** quand la boucle est en vigueur pour le clip à l'antenne — boucle du clip, boucle d'un élément de playlist ou boucle de plage — et quel que soit l'état (pause et cue compris) ; l'élément « État » ne dit BOUCLE qu'en lecture. La boucle du clip ne s'applique pas à un clip de playlist : le témoin reste alors éteint même si la touche Boucle est allumée. La boucle de **playlist** n'est pas signalée par ce témoin.
- Chaque élément s'affiche ou se masque, se place (X, Y en % de l'image) et se dimensionne (taille en % de la hauteur).
- Définition : pleine, 1280×720 ou moitié. La moitié exacte est une simple copie à pas 2 ; le descripteur de port annonce la définition pleine (cf. Bugs connus).
- **Images** : compteurs à l'image près (redessinés à chaque image) ; sinon à la seconde.
- **Préréglages** : une mise en page s'enregistre, se rappelle sur ce player, s'applique à plusieurs players d'un coup (« À d'autres players… »), et par macro.
- Macros : `osd_enable`, `osd_element`, `osd_res`, `osd_recall` ; seuils d'alerte dans l'arbre de paramètres ; état `osd_enabled`.
- **Mesure** : la fenêtre affiche le flux, la définition, les images/s, le temps de composition par image et les **éléments mis à jour par seconde** — les textes et barres refaits parce que leur contenu a changé (chaque compteur affiché à l'image près en refait un par image). Chaque image de sortie est composée une seule fois : ce chiffre mesure le travail utile, pas la cadence du flux.

## Sortie key (transparence du clip)

Un clip **avec transparence** — QuickTime Animation (ARGB), ProRes 4444 avec alpha — peut sortir en **fill + key** depuis ce seul player : l'image sur la sortie habituelle, sa **couche alpha** sur une sortie vidéo **`<player>_key`** (blanc = opaque, noir = transparent). Câblez le fill et le key sur les entrées d'un **keyer linéaire** du mélangeur.

- **Désactivée par défaut** : dans la colonne du player, **Sorties → Réglages…**, interrupteur **Sortie key**. Le player est alors redéployé (coupure de quelques secondes, après confirmation). Désactivée = **aucun** flux de plus (un ancien flux key est retiré).
- Le key est écrit **au même créneau** que son image : fill et key restent ensemble à l'image près, sans groupe de lecture synchrone. Les **paires fill / key** de la lecture synchrone restent là pour qui livre deux fichiers (un fill et un key séparés).
- Un clip **sans** transparence donne un key **blanc** (tout opaque) ; le **noir** (fin en noir, cellule vide) un key **noir**. L'état du player (`key_alpha`, lisible en condition de macro) dit si l'image à l'antenne porte une couche alpha.
- Le fill est **non prémultiplié** (comme les images fixes) : c'est ce qu'attend le keyer linéaire.
- **Décodage** : un ProRes 4444 1080p50 se décode à peine plus vite que la cadence sur 4 cœurs (mesuré le 2026-10-28 : ~30 images/s décodées et converties) — prévoyez davantage de cœurs pour ce player. Le QuickTime Animation tient ~64 images/s.
- Transcoder vers un ProRes 4444 **garde** désormais l'alpha de la source (transcodeur ≥ 0.13.2).
- Demande l'image média **0.28.2** ou plus récente.

