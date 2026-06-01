# Player

Player broadcast : lit un fichier ou une playlist depuis `/mnt/media` et le produit dans le pipeline MXL (shm vidéo + audio 8 canaux). Transport pro : timecode interpolé, timeline scrubbable, vitesse variable, marques In/Out, rundown.

## Charger un fichier

Depuis **Médias → Player** : choisir un fichier dans la liste ou saisir un chemin, puis cliquer **Charger**. Le player démarre la lecture immédiatement.

## Playlist (rundown)

Ajouter des clips à la playlist via le bouton **+ Playlist** ou depuis le plugin **Stockage** (bouton « Ajouter à la playlist »). Navigation dans le rundown : Plgoto, Plnext, Plprev.

Actions par clip :
- Double-clic : cue (pause sur la 1ère image)
- Clic + play : lecture directe
- Marques In/Out par clip

## Timecode

Le TC affiché est **interpolé à 60fps** entre les polls serveur (100ms). La timeline glisse en continu. Survoler la timeline affiche le TC correspondant sans modifier la position de lecture.

## Projet / Stockage

Si le container est associé à un projet, une bannière indique le projet. Les fichiers proviennent du dossier `/mnt/media` scopé au projet.

## Envoyer vers la playlist depuis le Stockage

Dans **Médias → Stockage** : cocher un ou plusieurs fichiers vidéo, puis cliquer **Ajouter à la playlist →** et choisir le player cible.

## Audio

8 canaux, VU-mètres par canal, mute/solo/gain par canal à chaud.

## Notes

- Les durées des clips sont sondées par ffprobe à la mise en playlist
- Formats supportés : mp4, mkv, mov, mxf, avi, ts, m2ts, et URL http(s)
