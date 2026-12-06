# Player — le lecteur de médias de Bobi.Studio

*[English version](README.en.md)*

Lit des fichiers et des playlists et les met à l'antenne sur le bus MXL. Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `plugins/player/`.

## Ce que ça fait

Un lecteur de diffusion : vidéo, audio et timecode, calés sur la grille PTP (genlock). Transport complet : lecture, pause, cue, vitesse de 0,25× à 4×, pas image par image, marques In/Out, boucle de plage.

Conteneurs lus : mp4, mkv, mov, mxf, avi, ts, m2ts et URL http(s). Formats vidéo décodés : H.264, H.265, MPEG-2 (dont XDCAM HD422), ProRes (dont 4444 avec alpha), DNxHD et DNxHR, QuickTime Animation, AV1, et plus largement ce que décode libav. Un clip qui n'est pas au format de la sortie est signalé ; le Transcoder en fait une version au bon format, que le player prend de lui-même.

![Console du Player : transport, playlist, aperçu et vu-mètres](docs/console.png)

## Playlist

Une entrée désigne un **média de la base**, pas un chemin : la playlist survit au déplacement d'un fichier et à l'import du projet sur une autre installation. Un média absent du nœud est rapatrié avant d'être lu, avec sa progression sur la ligne.

Chaque entrée a ses marques, sa boucle et sa pause de fin. L'enchaînement est automatique par défaut ; la playlist peut boucler.

Glisser un média pendant la lecture ne coupe rien : il devient le suivant.

## Lire pendant l'enregistrement

Un fichier qu'un Recorder est en train d'écrire (MOV ou MXF) se lit en différé. **DIRECT** reprend à 3 s du bord ; à la clôture du fichier, la fin devient une fin de clip normale.

## Plusieurs players ensemble

- **Lecture A/B/C** : plusieurs players se partagent une playlist, chacun prêt sur l'élément suivant pendant qu'un autre est à l'antenne.
- **Lecture synchrone** : plusieurs players lisent ensemble, à l'image près, un clip chacun.

## Sorties

| Flux | Contenu |
| --- | --- |
| `<hôte>` | vidéo |
| `<hôte>_audio` | 8 canaux, routage libre depuis les pistes du clip |
| `<hôte>_anc_1`, `_anc_2` | TC du clip, TC d'antenne (montant ou décompte) |
| `<hôte>_monitor` | écoute stéréo, solo comme sur une console |
| `<hôte>_osd` | option : vidéo avec nom, temps restant, playlist, niveaux incrustés |
| `<hôte>_key` | option : couche alpha d'un clip transparent, pour un keyer linéaire |

La sortie vidéo peut être publiée bande par bande (mode tranche) et en entrelacé natif.

![Sortie OSD : clip, temps écoulé et restant, position dans la playlist, clip suivant, niveaux](docs/osd.png)

## Macros et contrôle externe

Vingt-sept actions sont publiées aux macros et aux déclencheurs — lecture, cue, playlist, boucle, vitesse, routage audio, OSD — et l'état du player se lit en condition.

## Prérequis

Image média `bobi-media` 0.28.2 ou plus récente sur le nœud.

## Ressources

Trois cœurs épinglés, 2 Gio déclarés. Relevé le 2026-10-30 en 1080p50, sans playlist chargée : 98 à 149 Mio.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
