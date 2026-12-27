# MemeDL

Un lien de post partagé, un fichier dans le dossier « Memes » du NAS.

Le moteur est **gallery-dl** (et **yt-dlp** pour X/Twitter). Ce dépôt est la **source canonique du code de production** de MemDL : service HTTP d'entrée, pont ntfy, image Docker et tests.

## Source canonique et déploiement

- **Ce dépôt** contient le code de production : `memedl.py`, `memedl-ntfy.py`, `Dockerfile`, les tests `test_memedl_*.py` et `test_direct_media.py`.
- **Le déploiement Kubernetes vit dans `atostivint/rouedad-infra`** : `kubernetes/k3s/apps/memes/` (Deployment, Service, Ingress, PVC, ExternalSecrets) et `.github/workflows/build-memes.yml`.
- `rouedad-infra` référence ce dépôt comme **sous-module** à `kubernetes/k3s/apps/memes/image`. Le workflow `build-memes.yml` construit l'image `ghcr.io/atostivint/memedl` depuis ce sous-module et pousse `latest`, le tag `IMAGE_TAG` et le SHA du commit d'infra.
- Le sync `orchestration/scripts/sync-rouedad.mjs` avance le sous-module dans `rouedad-infra` dès que `main` de ce dépôt a de nouveaux commits, et met à jour `IMAGE_TAG` ainsi que les tags d'image dans `deployment.yaml`. Un merge sur `rouedad-infra@master` déclenche l'apply CI.

## Composants

- `memedl.py` — service HTTP (stdlib uniquement) : `POST /hook` accepte du texte brut, `{"url": "..."}` ou un formulaire `url=...`. File d'attente sériale, renommage atomique depuis un dossier temporaire, galerie HTML, `GET /f/<nom>`, `GET /healthz`. Authentification par `?token=` ou en-tête `X-Token`. Renommage OCR local (tesseract) puis vision via la passerelle BC-250 si le modèle est annoncé.
- `memedl-ntfy.py` — abonné au flux ntfy : reprise au dernier identifiant de message traité, extraction de la première URL, envoi vers `/hook`.
- `Dockerfile` — image Python 3.12 avec `gallery-dl`, `yt-dlp`, `ffmpeg`, `tesseract` (fra/eng), `Pillow` et `curl`.

## Formats pris en charge

- **Photos** : `gallery-dl` récupère l'original.
- **Vidéos avec son** : `yt-dlp -f "bv*+ba/b"` puis fusion.
- **GIFs** : détection de l'absence de piste audio avec `ffprobe`, conversion en vrai `.gif` avec `ffmpeg` (15 images/s, 480 px de large maximum).

## Configuration

Variables lues par `memedl.py` :

- `MEMEDL_DIR` — dossier de destination (défaut `~/memes`)
- `MEMEDL_PORT` — défaut `8765`
- `MEMEDL_BIND` — défaut `127.0.0.1`
- `MEMEDL_TOKEN` — généré et affiché au démarrage s'il est absent
- `MEMEDL_COOKIES` — fichier `cookies.txt` au format Netscape
- `MEMEDL_COOKIES_STORE` — fichier géré par la page `/cookies` (défaut : `MEMEDL_COOKIES`)
- `MEMEDL_COOKIES_NO_AUTH` — `1`/`true`/`on` : `/cookies` accessible sans token sur le LAN (le reste et le téléchargement restent protégés ; les POST cross-origin sans token sont refusés, les clients sans en-têtes navigateur comme curl restent acceptés)
- `MEMEDL_GATEWAY`, `MEMEDL_GATEWAY_API_KEY`, `MEMEDL_VL_MODEL` — renommage vision via la passerelle BC-250 (optionnel)
- `MEMEDL_WEBP_TO` — conversion WebP (`jpg`, `png` ou vide)
- `MEMEDL_RENAME_POLL`, `MEMEDL_RENAME_BATCH` — passe de renommage automatique

Variables lues par `memedl-ntfy.py` : `NT_MEMEDL_TOPIC`, `NT_MEMEDL_BASE`, `NT_MEMEDL_HOOK`, `NT_MEMEDL_TOKEN_FILE`, `NT_MEMEDL_HOOK_TOKEN_FILE`, `NT_MEMEDL_SINCE_FILE`, `NT_MEMEDL_PUBLISH_TOKEN_FILE`, `NT_MEMEDL_FIRST_LOOKBACK`.

## Rejouer les liens en échec

`replay_failed.py` (stdlib uniquement, inclus dans l'image) relit les échecs de
`/data/memedl.log` (et, en option, le cache ntfy), retire les URL déjà dans
`memedl-seen.txt`, puis renvoie les liens vers `/hook` un par un.

```bash
python replay_failed.py --dry-run
python replay_failed.py --log /data/memedl.log --seen /data/memedl-seen.txt \
    --state /data/.state/replay-state.json
```

Défauts : sites `instagram,x` (reddit exclu), ordre `newest`, 180 s entre deux
envois, 20/heure, 30/jour, arrêt après 5 échecs consécutifs. Le jeton est lu
dans `--token-file` (`/secrets/memedl.token`) ou `MEMEDL_TOKEN` et n'est jamais
affiché. `--dry-run` n'envoie aucun POST et n'écrit pas l'état.

Un lien déjà soumis n'est ignoré que si aucun `FAIL` plus récent n'apparaît dans
le journal ; `memedl-seen.txt` reste la référence du téléchargement réussi.
L'état est vérifié inscriptible avant le premier envoi et tout échec d'écriture
arrête les POST. Codes de sortie : `0` terminé/dry-run/limite, `2`
configuration ou jeton absent, `3` échecs consécutifs, `4` plafond horaire, `5`
plafond journalier, `6` état non sauvegardable, `130` interruption clavier.

## Tests

```bash
python -m unittest discover -s . -p "test_memedl_*.py" -v
python test_direct_media.py
```

## Sécurité

- Le token dans l'URL est l'authentification : ne pas partager le lien de la galerie.
- Lier `127.0.0.1` et laisser le reverse proxy qui termine TLS exposer le service.
- Ne jamais committer de cookies, token ou secret dans ce dépôt.
- Les valeurs par défaut de ce dépôt public sont génériques ; le déploiement de production fournit les URLs réelles par variables d'environnement.
