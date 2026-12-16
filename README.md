# ReparVideo

Application Windows qui répare les vidéos MP4 dont certains blocs de 8 Ko ont été brouillés au téléchargement
(début du fichier, autour de 1 Mo et de 2 Mo). Ces fichiers ne s'ouvrent dans aucun lecteur : l'en-tête et
une partie de l'index sont illisibles, alors que l'image et le son sont presque entièrement intacts.

## Utilisation

1. Dézipper `ReparVideo-windows.zip` puis lancer `reparvideo.exe`.
2. Glisser-déposer un dossier (ou des vidéos), ou coller son chemin puis cliquer **Analyser**.
3. Cliquer **Réparer**. Chaque vidéo réparée est écrite à côté de l'originale sous le nom `…_repare.mp4`.
   Les fichiers d'origine ne sont jamais modifiés.

Les **modèles** sont des vidéos saines venant de la même source (même encodeur). Par défaut, ReparVideo les
cherche dans le dossier parent des vidéos à réparer. On peut aussi choisir un dossier de modèles.

## Ce qui est réparé

- L'en-tête (ftyp/moov) et les paramètres du codec (HEVC ou H.264), repris d'un modèle.
- La résolution, retrouvée par essais de décodage.
- Les tables d'index brouillées (positions, tailles, durées, images clés), recalculées.
- Les tailles des trames audio AAC perdues, retrouvées avec le décodeur.
- Les téléchargements incomplets : la partie présente est récupérée.

Les blocs brouillés au milieu des données d'image restent perdus : ils donnent quelques défauts brefs
(environ 0,1 % des images).

## Structure

- `engine/` : moteur Python (PyAV/FFmpeg). Il s'utilise aussi en ligne de commande :
  `python reparvideo_engine.py scan DOSSIER` ou `python reparvideo_engine.py repair [--library DOSSIER] FICHIERS…`.
  Il émet une ligne JSON par événement.
- `app/` : interface Flutter (Windows). Elle lance `engine/reparvideo-engine.exe`.
- `.github/workflows/deploy.yml` : à chaque push, teste et compile le moteur (PyInstaller) et l'application, puis produit le zip (onglet Actions).
  Un tag `v*` publie une release.

## Développement

```
cd engine
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m unittest discover -s tests

cd ..\app
flutter run -d windows   # utilise automatiquement engine\.venv
```
