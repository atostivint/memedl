#!/usr/bin/env python3
"""memedl — receive a post URL (X/Twitter, Instagram, ...) and fetch its media.

Stdlib only. Intake:  POST /hook  (plain text body, JSON {"url": ...}, or form url=...)
Gallery:  GET  /            -> HTML grid of downloaded files
File:     GET  /f/<path>    -> raw file (sous-dossiers / inbox par jour inclus)
Cookies:  GET  /cookies     -> page de configuration des cookies Instagram
          POST /cookies     -> enregistre une commande curl (form: curl, site)
          POST /cookies/test -> teste la session Instagram avec les cookies enregistres
          GET  /cookies/download -> telecharge cookies.txt (token obligatoire)
Nom final: <jour>-<HH>-<MM>-<slug>.<ext> (heure de Paris)
Temp:     <DIR>/../.tmp      -> telechargements en cours, hors du partage visible
Doublons: <DIR>/_doublons    -> copies identiques (SHA-256), hors galerie
Health:   GET  /healthz
Rename:   POST /hook avec /rename (ou passe auto en arriere-plan)
Dedup:    POST /hook avec /dedup-dry (rapport) ou /dedup (deplace les doublons)

Config via env:
  MEMEDL_DIR      destination folder            (default ~/memes)
  MEMEDL_PORT     listen port                   (default 8765)
  MEMEDL_TOKEN    shared secret; require ?token= or X-Token header (default: generated at startup and printed)
  MEMEDL_COOKIES  cookies.txt for instagram     (optional)
  MEMEDL_COOKIES_STORE  chemin du cookies.txt gere par /cookies (defaut: MEMEDL_COOKIES)
  MEMEDL_COOKIES_NO_AUTH 1/true/on: /cookies accessible sans token (LAN seulement)
  MEMEDL_BIND     bind address                  (default 127.0.0.1)
  MEMEDL_XBB_URL  XBackBone base URL, e.g. https://xbackbone.example.invalid  (optional: mirror uploads)
  MEMEDL_XBB_TOKEN_FILE  file holding the XBackBone API token               (required for mirroring)
  MEMEDL_RENAME_POLL     surveillance de la carte BC-250, en secondes        (default 60)
  MEMEDL_RENAME_BATCH    images traitees par passe auto si la carte est libre (default 25, max 25)
  MEMEDL_NTFY_URL        base ntfy pour les alertes de renommage              (optional)
  MEMEDL_NTFY_TOPIC      topic ntfy des alertes                              (required with URL)
  MEMEDL_NTFY_TOKEN_FILE file holding the ntfy access token                   (required with URL)
"""
import hashlib
import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit

try:
    import cookies_store
except ModuleNotFoundError:  # import depuis un autre dossier que celui du script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import cookies_store

DIR = Path(os.environ.get("MEMEDL_DIR") or Path.home() / "memes").expanduser()
PORT = int(os.environ.get("MEMEDL_PORT", "8765"))
BIND = os.environ.get("MEMEDL_BIND", "127.0.0.1")
TOKEN = os.environ.get("MEMEDL_TOKEN") or secrets.token_urlsafe(12)
COOKIES = os.environ.get("MEMEDL_COOKIES", "")
# Le fichier gere par la page /cookies. Retombe sur MEMEDL_COOKIES (chemin
# historique) quand MEMEDL_COOKIES_STORE n'est pas defini.
COOKIES_STORE = os.environ.get("MEMEDL_COOKIES_STORE") or COOKIES
COOKIES_NO_AUTH = (os.environ.get("MEMEDL_COOKIES_NO_AUTH") or "").strip().lower() in {"1", "true", "on"}
COOKIES_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
MAX_COOKIES_POST = cookies_store.MAX_INPUT_BYTES + 64 * 1024
COOKIE_SITES = {"instagram": ".instagram.com"}
COOKIES_TEST_TIMEOUT = 20
# Les sites servent souvent du WebP ; ce réglage convertit à l'arrivée.
# "png" (défaut), "jpg" (bien plus léger) ou "" pour ne rien convertir.
WEBP_TO = os.environ.get("MEMEDL_WEBP_TO", "png").strip().lower()
XBB_URL = (os.environ.get("MEMEDL_XBB_URL") or "").rstrip("/")
XBB_TOKEN_FILE = os.environ.get("MEMEDL_XBB_TOKEN_FILE", "")
GDL = shutil.which("gallery-dl") or "/opt/memedl-venv/bin/gallery-dl"
YTDLP = shutil.which("yt-dlp") or "/opt/memedl-venv/bin/yt-dlp"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
# Images de commentaire (TikTok, Instagram) : ce sont des fichiers CDN directs,
# pas des posts. gallery-dl ne sait pas les découvrir depuis l'URL de la page.
DIRECT_MEDIA_HOSTS = (
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
    "byteimg.com", "byteimgcdn.com", "pstatp.com",
    "cdninstagram.com", "fbcdn.net",
)
SOCIAL_HOSTS = X_HOSTS | {"reddit.com", "www.reddit.com", "old.reddit.com",
                          "new.reddit.com", "instagram.com", "www.instagram.com",
                          "tiktok.com", "www.tiktok.com"}
MEDIA_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "image", "mp4", "webm"}
CONTENT_EXTS = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                "image/webp": ".webp", "video/mp4": ".mp4", "video/webm": ".webm"}
MAX_DIRECT_BYTES = 200 * 1024 * 1024
LOG = DIR.parent / "memedl.log"
SEEN = DIR.parent / "memedl-seen.txt"
LINKS = DIR.parent / "memedl-links.jsonl"

# La date d'envoi du lien ntfy est conservee sur le PVC : elle survit au
# redemarrage du pod et sert de dossier (inbox du jour) et de prefixe au nom.
SENT_FILE = DIR.parent / ".state" / "sent-dates.json"
SENT_DATES: dict[str, str] = {}
# Une image dont ni l'OCR ni la vision ne tirent un nom est réessayée quelques
# fois, puis retirée de la passe auto. Sinon la même image relance une requête
# vision toutes les 60 s et la BC-250 ne s'endort jamais. Le nom machine reste
# sur le PVC ; un /rename manuel rejoue les images ignorées.
UNNAMEABLE_FILE = DIR.parent / ".state" / "unnameable.json"
UNNAMEABLE: dict[str, int] = {}
# Cache disque des SHA-256 : les fichiers restent la source de vérité. Une
# entrée n'est réutilisée que si (taille, mtime_ns) correspondent encore.
HASH_CACHE_FILE = DIR.parent / ".state" / "hash-cache.json"
HASH_CACHE_SCHEMA_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UNNAMEABLE_LIMIT = max(1, int(os.environ.get("MEMEDL_UNNAMEABLE_LIMIT", "3")))
GATEWAY = (os.environ.get("MEMEDL_GATEWAY") or "http://localhost:8100").rstrip("/")
GATEWAY_API_KEY = (os.environ.get("MEMEDL_GATEWAY_API_KEY") or "").strip()
VL_URL = f"{GATEWAY}/v1/chat/completions"
VL_MODEL = os.environ.get("MEMEDL_VL_MODEL") or "Qwen2.5-VL-7B-Instruct-Q4_K_M"
NO_VISION = os.environ.get("MEMEDL_NO_VISION", "") in {"1", "true", "on"}
MAX_RENAME = 25
# Passe auto : surveiller la carte et traiter un gros lot dès qu'elle est libre,
# au lieu de 5 images toutes les 10 minutes sur une carte occupée.
RENAME_POLL = max(10, int(os.environ.get("MEMEDL_RENAME_POLL", "60")))
RENAME_BATCH = min(MAX_RENAME, max(1, int(os.environ.get("MEMEDL_RENAME_BATCH", str(MAX_RENAME)))))
# Alertes de renommage : publiées sur le topic ntfy (sans URL, pour que le pont
# ne les prenne pas pour des liens à télécharger). Un seul message par
# MEMEDL_ALERT_COOLDOWN secondes pour les échecs ordinaires ; les images qui
# viennent d'être abandonnées passent outre (force=True).
NTFY_URL = (os.environ.get("MEMEDL_NTFY_URL") or "").rstrip("/")
NTFY_TOPIC = (os.environ.get("MEMEDL_NTFY_TOPIC") or "").strip()
NTFY_TOKEN_FILE = os.environ.get("MEMEDL_NTFY_TOKEN_FILE", "")
ALERT_COOLDOWN = max(60, int(os.environ.get("MEMEDL_ALERT_COOLDOWN", "1800")))
ALERT_LOCK = threading.Lock()
LAST_ALERT_AT = 0.0
# Backoff après un échec 5xx de vision_slug : chaque HTTP 500 de llama-swap
# remet à zéro le compteur d'inactivité de la BC-250, la carte ne se met
# jamais en veille. Après N échecs 5xx consécutifs, la passe auto dort
# 300 -> 900 -> 3600 s (plafond BACKOFF_MAX) au lieu de RENAME_POLL ; toute
# passe qui se déroule sans 5xx réinitialise le compteur.
BACKOFF_STEPS = (300, 900, 3600)
BACKOFF_MAX = 3600
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
MEDIA_EXT = IMG_EXT + (".mp4", ".webm", ".mov")
DUP_DIR = DIR / "_doublons"
COMMANDS = "/help /status /rename /dedup-dry /dedup"
# Le pod tourne en UTC ; Explorer affiche l'heure locale.
PARIS = ZoneInfo("Europe/Paris")

DIR.mkdir(parents=True, exist_ok=True)
SENT_FILE.parent.mkdir(parents=True, exist_ok=True)
SEEN.touch(exist_ok=True)
QUEUE: "list[tuple[str, str, str]]" = []
QLOCK = threading.Lock()
# Index SHA-256 -> chemin du premier exemplaire conservé. La source de vérité
# reste les fichiers : l'index se reconstruit au démarrage, sans journal à tenir.
HASHES: dict[str, Path] = {}
HASH_LOCK = threading.Lock()
# L'index SHA-256 se reconstruit en lisant tout le partage NAS (~2 Go, plusieurs
# minutes) : il ne doit jamais retarder /healthz ni bloquer la sonde liveness.
# Worker et renamer attendent cet événement avant de toucher aux fichiers.
HASHES_READY = threading.Event()
STATS = {"ok": 0, "fail": 0, "running": None, "renamed": 0,
         "rename_failed": 0, "dupes": 0,
         "vision_5xx": 0, "vision_backoff_s": 0,
         "unnameable": 0}


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with LOG.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_sent_dates() -> None:
    try:
        SENT_DATES.update(json.loads(SENT_FILE.read_text()))
    except Exception:
        pass


def save_sent_dates() -> None:
    try:
        SENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SENT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(SENT_DATES))
        tmp.replace(SENT_FILE)
    except OSError as exc:
        log(f"SENT-DATES FAIL {exc}")


def load_unnameable() -> None:
    try:
        raw = json.loads(UNNAMEABLE_FILE.read_text())
        if isinstance(raw, dict):
            UNNAMEABLE.update({str(k): int(v) for k, v in raw.items()
                               if str(v).isdigit()})
    except Exception:
        pass


def save_unnameable() -> None:
    try:
        UNNAMEABLE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = UNNAMEABLE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(UNNAMEABLE))
        tmp.replace(UNNAMEABLE_FILE)
    except OSError as exc:
        log(f"UNNAMEABLE FAIL {exc}")


def send_alert(text: str, force: bool = False) -> bool:
    """Prévient Elektro sur le topic ntfy qu'un renommage n'aboutit pas.

    Le texte ne doit contenir aucune URL : le pont ntfy écoute le même topic
    et la prendrait pour un lien à télécharger. Sans configuration ntfy, la
    fonction ne fait rien (les logs restent la seule trace).
    """
    global LAST_ALERT_AT
    if not (NTFY_URL and NTFY_TOPIC and NTFY_TOKEN_FILE):
        return False
    now = time.monotonic()
    with ALERT_LOCK:
        if not force and now - LAST_ALERT_AT < ALERT_COOLDOWN:
            return False
        # Une alerte forcee (ex. echec Instagram) ne doit pas repousser le
        # cooldown des alertes ordinaires (renommage) : seul un envoi non
        # force met a jour LAST_ALERT_AT.
        if not force:
            LAST_ALERT_AT = now
    try:
        token = Path(NTFY_TOKEN_FILE).read_text().strip()
        if not token:
            log("alerte ntfy impossible: jeton vide")
            return False
        req = urllib.request.Request(
            f"{NTFY_URL}/{NTFY_TOPIC}", data=text.encode(),
            headers={"Authorization": f"Bearer {token}", "Title": "MemeDL",
                     "Priority": "default", "Tags": "warning",
                     "User-Agent": "memedl/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            log(f"alerte ntfy publiee ({resp.status}): {text[:140]}")
        return True
    except Exception as exc:  # noqa: BLE001 - une alerte ne casse pas la passe
        log(f"alerte ntfy FAIL: {exc}")
        return False


def sent_date(name: str, fallback_path: Path | None = None) -> str:
    """Jour d'envoi du lien ntfy, ou date de création du fichier à défaut."""
    known = SENT_DATES.get(name)
    if known:
        return known
    if fallback_path is not None:
        try:
            return datetime.fromtimestamp(fallback_path.stat().st_mtime).strftime("%Y-%m-%d")
        except OSError:
            pass
    return datetime.now().strftime("%Y-%m-%d")


def already_seen(url: str) -> bool:
    key = url.split("?")[0].rstrip("/")
    return any(l.strip() == key for l in SEEN.read_text().splitlines())


def remember(url: str) -> None:
    with SEEN.open("a") as fh:
        fh.write(url.split("?")[0].rstrip("/") + "\n")


# ---------------------------------------------------------------- dedup SHA-256
def media_files() -> list[Path]:
    """Médias de la bibliothèque, hors doublons rangés et téléchargements en cours."""
    return sorted(p for p in DIR.rglob("*")
                  if p.is_file() and not p.name.startswith(".")
                  and p.suffix.lower() in MEDIA_EXT
                  and "_doublons" not in p.relative_to(DIR).parts
                  and ".tmp" not in p.relative_to(DIR).parts)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_cache_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    size = entry.get("size")
    mtime_ns = entry.get("mtime_ns")
    digest = entry.get("sha256")
    return (isinstance(size, int) and not isinstance(size, bool) and size >= 0
            and isinstance(mtime_ns, int) and not isinstance(mtime_ns, bool)
            and isinstance(digest, str)
            and bool(HASH_CACHE_SCHEMA_SHA256_RE.fullmatch(digest)))


def _load_hash_cache() -> dict[str, dict]:
    """Lit le cache disque ; absent, corrompu ou mal formé => cache vide."""
    try:
        raw = json.loads(HASH_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    cache: dict[str, dict] = {}
    for rel, entry in raw.items():
        if isinstance(rel, str) and rel and _valid_cache_entry(entry):
            cache[rel] = {"size": entry["size"], "mtime_ns": entry["mtime_ns"],
                          "sha256": entry["sha256"]}
    return cache


def _save_hash_cache(cache: dict[str, dict]) -> None:
    tmp: Path | None = None
    try:
        HASH_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = HASH_CACHE_FILE.with_name(
            f"{HASH_CACHE_FILE.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, HASH_CACHE_FILE)
        tmp = None
    except OSError as exc:
        log(f"HASH-CACHE FAIL {exc}")
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _rel_key(path: Path) -> str | None:
    try:
        return path.relative_to(DIR).as_posix()
    except ValueError:
        return None


def _is_dup_path(path: Path) -> bool:
    try:
        return "_doublons" in path.relative_to(DIR).parts
    except ValueError:
        return False


def _hash_stable_stat(path: Path) -> tuple[str, dict]:
    """Hache path avec un stat stable avant/après lecture (sinon réessaie)."""
    for _ in range(3):
        st_before = path.stat()
        digest = sha256_file(path)
        st_after = path.stat()
        if (st_before.st_size == st_after.st_size
                and st_before.st_mtime_ns == st_after.st_mtime_ns):
            return digest, {"size": st_after.st_size,
                            "mtime_ns": st_after.st_mtime_ns,
                            "sha256": digest}
    raise OSError(f"fichier modifie pendant le hachage: {path.name}")


def _update_hash_cache(add: dict[str | None, dict | None] | None = None,
                       remove: tuple[str | None, ...] = ()) -> None:
    adds = {rel: entry for rel, entry in (add or {}).items()
            if rel is not None and entry is not None}
    removals = [rel for rel in remove if rel is not None]
    if not adds and not removals:
        return
    cache = _load_hash_cache()
    if not adds and not any(rel in cache for rel in removals):
        return
    for rel in removals:
        cache.pop(rel, None)
    cache.update(adds)
    _save_hash_cache(cache)


def load_hashes() -> int:
    """Reconstruit l'index depuis les fichiers (cache disque incrémental)."""
    with HASH_LOCK:
        cache = _load_hash_cache()
        new_cache: dict[str, dict] = {}
        HASHES.clear()
        reused = computed = 0
        for path in media_files():
            try:
                st = path.stat()
            except OSError as exc:
                log(f"HASH FAIL {path.name} {exc}")
                continue
            rel = path.relative_to(DIR).as_posix()
            entry = cache.get(rel)
            if (entry is not None and entry["size"] == st.st_size
                    and entry["mtime_ns"] == st.st_mtime_ns):
                digest = entry["sha256"]
                reused += 1
            else:
                try:
                    digest = sha256_file(path)
                except OSError as exc:
                    log(f"HASH FAIL {path.name} {exc}")
                    continue
                computed += 1
            new_cache[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                              "sha256": digest}
            HASHES.setdefault(digest, path)
        _save_hash_cache(new_cache)
        log(f"dedup: {len(HASHES)} media(s) indexe(s) "
            f"({reused} depuis cache, {computed} hashes)")
    return len(HASHES)


def reindex_after_rename(old: Path, new: Path) -> None:
    with HASH_LOCK:
        old_rel = _rel_key(old)
        new_rel = _rel_key(new)
        cache = _load_hash_cache()
        old_entry = cache.get(old_rel) if old_rel is not None else None
        stale = [d for d, path in HASHES.items() if path == old]
        candidate = (stale[0] if stale else
                     old_entry["sha256"] if old_entry is not None else None)
        try:
            new_st = new.stat()
        except OSError as exc:
            log(f"HASH FAIL {new.name} {exc}")
            for d in stale:
                HASHES.pop(d, None)
            _update_hash_cache(remove=(old_rel,))
            return
        # Ne réutilise un digest que si l'entrée source correspond encore au
        # fichier renommé : sinon le cache lierait le nouveau stat à un vieux sha.
        verified = (
            candidate is not None and old_entry is not None
            and old_entry["sha256"] == candidate
            and old_entry["size"] == new_st.st_size
            and old_entry["mtime_ns"] == new_st.st_mtime_ns)
        if verified:
            digest = candidate
            entry = {"size": new_st.st_size, "mtime_ns": new_st.st_mtime_ns,
                     "sha256": digest}
        else:
            try:
                digest, entry = _hash_stable_stat(new)
            except OSError as exc:
                log(f"HASH FAIL {new.name} {exc}")
                for d in stale:
                    HASHES.pop(d, None)
                _update_hash_cache(remove=(old_rel,))
                return
        for d in stale:
            if HASHES.get(d) == old:
                HASHES.pop(d, None)
        HASHES.setdefault(digest, new)
        _update_hash_cache(add={new_rel: entry}, remove=(old_rel,))


def unique_dest(folder: Path, name: str) -> Path:
    dest = folder / name
    n = 2
    while dest.exists():
        dest = folder / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    return dest


def place_media(src: Path, day: str, prefix: str, index: int) -> Path | None:
    """Range un média ; une copie identique part dans _doublons et renvoie None."""
    src_st = src.stat()
    digest = sha256_file(src)
    recorded = (src_st.st_size, src_st.st_mtime_ns)
    suffix = src.suffix.lower()
    with HASH_LOCK:
        src_rel = _rel_key(src)
        initial_dup = digest in HASHES
        if initial_dup:
            DUP_DIR.mkdir(parents=True, exist_ok=True)
            dest = unique_dest(DUP_DIR, f"{prefix}-{index:02d}{suffix}")
        else:
            box = DIR / day
            box.mkdir(parents=True, exist_ok=True)
            dest = box / f"{prefix}-{index:02d}{suffix}"
        first_dest_rel = _rel_key(dest)
        src.replace(dest)
        try:
            dest_st = dest.stat()
        except OSError:
            dest_st = None
        if (dest_st is not None
                and (dest_st.st_size, dest_st.st_mtime_ns) == recorded):
            entry = {"size": dest_st.st_size, "mtime_ns": dest_st.st_mtime_ns,
                     "sha256": digest}
        else:
            # La source a changé entre le hash et le déplacement : on rehache
            # la destination et on réévalue la décision doublon/unique.
            try:
                digest, entry = _hash_stable_stat(dest)
            except OSError as exc:
                log(f"HASH FAIL {dest.name} {exc}")
                _update_hash_cache(remove=(src_rel, first_dest_rel))
                return None if initial_dup else dest
        if digest in HASHES:
            if not _is_dup_path(dest):
                DUP_DIR.mkdir(parents=True, exist_ok=True)
                dup_dest = unique_dest(DUP_DIR,
                                       f"{prefix}-{index:02d}{suffix}")
                dest.replace(dup_dest)
                dest = dup_dest
            STATS["dupes"] += 1
            kept = HASHES[digest]
            kept_name = kept.relative_to(DIR).as_posix() if DIR in kept.parents else kept.name
            _update_hash_cache(remove=(src_rel, first_dest_rel, _rel_key(dest)))
            log(f"DOUBLON {dest.name} == {kept_name} -> _doublons/")
            return None
        if _is_dup_path(dest):
            box = DIR / day
            box.mkdir(parents=True, exist_ok=True)
            final_dest = box / f"{prefix}-{index:02d}{suffix}"
            if dest != final_dest:
                dest.replace(final_dest)
                dest = final_dest
            try:
                st_check = dest.stat()
            except OSError:
                st_check = None
            if (st_check is None or st_check.st_size != entry["size"]
                    or st_check.st_mtime_ns != entry["mtime_ns"]):
                try:
                    digest, entry = _hash_stable_stat(dest)
                except OSError as exc:
                    log(f"HASH FAIL {dest.name} {exc}")
                    _update_hash_cache(remove=(src_rel, first_dest_rel))
                    return dest
        HASHES.setdefault(digest, dest)
        _update_hash_cache(add={_rel_key(dest): entry},
                           remove=(src_rel, first_dest_rel))
        return dest


def dedup_existing(dry_run: bool = True) -> tuple[int, int]:
    """Range les doublons déjà présents. Retourne (groupes vus, fichiers déplacés)."""
    seen: dict[str, Path] = {}
    groups = moved = 0
    for path in media_files():
        try:
            digest = sha256_file(path)
        except OSError as exc:
            log(f"HASH FAIL {path.name} {exc}")
            continue
        if digest not in seen:
            seen[digest] = path
            continue
        groups += 1
        rel = path.relative_to(DIR).as_posix()
        kept = seen[digest].relative_to(DIR).as_posix()
        if dry_run:
            log(f"DOUBLON DRY {rel} == {kept}")
            continue
        DUP_DIR.mkdir(parents=True, exist_ok=True)
        dest = unique_dest(DUP_DIR, path.name)
        path.replace(dest)
        STATS["dupes"] += 1
        moved += 1
        log(f"DOUBLON {rel} -> _doublons/{dest.name}")
    if not dry_run:
        load_hashes()
    return groups, moved


def slug(url: str) -> str:
    m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    if m:
        return m.group(1)
    tail = urlparse(url).path.rstrip("/").split("/")[-1] or "item"
    return re.sub(r"[^A-Za-z0-9_-]", "_", tail)[:40]


def xbb_token() -> str:
    if not (XBB_URL and XBB_TOKEN_FILE):
        return ""
    try:
        return Path(XBB_TOKEN_FILE).read_text().strip()
    except OSError:
        return ""


def upload_to_xbb(path: Path) -> str:
    """Mirror one file into XBackBone (ShareX-style /upload) and return its share URL.

    Contract verified against XBackBone 3.8.2: form fields `token` + `upload` (a `files[]`
    field makes the app throw a Slim 500), reply `{"message":"OK","url":...}`.
    """
    token = xbb_token()
    if not token:
        return ""
    boundary = "----memedl" + uuid.uuid4().hex
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="token"\r\n\r\n{token}\r\n'.encode(),
        (f'--{boundary}\r\nContent-Disposition: form-data; name="upload"; '
         f'filename="{path.name}"\r\nContent-Type: {ctype}\r\n\r\n').encode(),
        path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(
        f"{XBB_URL}/upload", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "User-Agent": "memedl/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        log(f"XBB FAIL {path.name} http={exc.code} {exc.read()[:200]!r}")
        return ""
    except Exception as exc:  # noqa: BLE001 - network layer
        log(f"XBB FAIL {path.name} {exc}")
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        log(f"XBB FAIL {path.name} non-json {raw[:200]!r}")
        return ""
    if data.get("message") != "OK":
        log(f"XBB FAIL {path.name} message={data.get('message')!r}")
        return ""
    url = data.get("url") or ""
    if not url:
        log(f"XBB FAIL {path.name} no url {raw[:200]!r}")
        return ""
    with LINKS.open("a") as fh:
        fh.write(json.dumps({"file": path.name, "url": url}) + "\n")
    log(f"XBB OK {path.name} {url}")
    return url


def load_links() -> dict:
    out: dict = {}
    try:
        for line in LINKS.read_text().splitlines():
            try:
                rec = json.loads(line)
                out[rec["file"]] = rec["url"]
            except (json.JSONDecodeError, KeyError):
                continue
    except OSError:
        pass
    return out


def convert_webp(path: Path) -> Path:
    """WebP -> PNG (ou JPEG) via ffmpeg. En cas d'échec, on garde le WebP d'origine."""
    if WEBP_TO not in ("png", "jpg"):
        return path
    out = path.with_suffix("." + WEBP_TO)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), str(out)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"CONVERT FAIL {path.name} {exc}")
        return path
    if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        log(f"CONVERT FAIL {path.name} {res.stderr.strip()[-200:]}")
        out.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    log(f"CONVERT {path.name} -> {out.name}")
    return out


def is_x(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() in X_HOSTS


def is_instagram(url: str) -> bool:
    """Vrai si l'URL pointe sur instagram.com ou l'un de ses sous-domaines."""
    host = (urlparse(url).hostname or "").lower()
    return host == "instagram.com" or host.endswith(".instagram.com")


ALERT_REASON_MAX = 160


ALERT_SECRET_RE = re.compile(
    r"(?i)\b[a-z0-9_-]*(?:token|sessionid|session_id|password|passwd|secret|"
    r"api_key|apikey|cookie|authorization)\s*[:=]\s*[^\s,;&]+")
ALERT_HEADER_RE = re.compile(
    r"(?i)\b(?:set-cookie|cookie|authorization)\s*:[^\n]*")
ALERT_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
ALERT_SCHEME_URL_RE = re.compile(r"(?i)\bhttps?:(?://)?\S*")
ALERT_WWW_RE = re.compile(r"(?i)\bwww\.\S+")
ALERT_BARE_DOMAIN_RE = re.compile(
    r"(?i)\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?")


def sanitize_alert_reason(reason: str, max_len: int = ALERT_REASON_MAX) -> str:
    """Nettoie une raison d'echec pour ntfy : sans URL, secret ni saut de ligne."""
    text = reason or ""
    # En-tetes sensibles : toute la ligne (cookie, authorization).
    text = ALERT_HEADER_RE.sub("", text)
    text = ALERT_BEARER_RE.sub("Bearer [redacted]", text)
    # Fragments token=..., sessionid=..., password=... : valeur retiree.
    text = ALERT_SECRET_RE.sub("[redacted]", text)
    # URLs avec schema (majuscules compris, schema seul ou tronque).
    text = ALERT_SCHEME_URL_RE.sub("", text)
    # URLs sans schema : www.xxx... puis domaine nu eventuellement suivi d'un chemin.
    text = ALERT_WWW_RE.sub("", text)
    text = ALERT_BARE_DOMAIN_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len].rstrip()


def notify_instagram_failure(reason: str = "") -> bool:
    """Alerte ntfy immediate (sans cooldown) apres un echec Instagram."""
    clean = sanitize_alert_reason(reason)
    if clean:
        text = f"MemeDL: echec telechargement Instagram ({clean})"
    else:
        text = "MemeDL: echec telechargement Instagram"
    try:
        return send_alert(text, force=True)
    except Exception as exc:  # noqa: BLE001 - une alerte ne casse pas le worker
        log(f"alerte ntfy FAIL: {exc}")
        return False


def has_audio(path: Path) -> bool:
    """Vrai si le fichier a un flux audio. En cas de doute, on ne convertit pas."""
    try:
        res = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"FFPROBE FAIL {path.name} {exc}")
        return True
    return bool(res.stdout.strip())


def convert_to_gif(path: Path) -> Path:
    """MP4 muet de X -> vrai .gif. Si ffmpeg échoue, le MP4 est conservé."""
    out = path.with_suffix(".gif")
    vf = "fps=15,scale='min(480,iw)':-1:flags=lanczos"
    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", str(path), "-vf", vf, str(out)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"GIF CONVERT FAIL {path.name} {exc}")
        return path
    if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        log(f"GIF CONVERT FAIL {path.name} {res.stderr.strip()[-200:]}")
        out.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    log(f"GIF CONVERT {out.name}")
    return out


class _FetchResult:
    """Petit façade pour garder le contrat (returncode, stderr) de subprocess."""

    def __init__(self, code: int, stderr: str = ""):
        self.returncode = code
        self.stderr = stderr


def is_direct_media(url: str) -> bool:
    """Vrai pour un fichier image/vidéo servi en direct, pas une page de réseau social."""
    host = (urlparse(url).hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in DIRECT_MEDIA_HOSTS):
        return True
    if host in SOCIAL_HOSTS or any(host == h or host.endswith("." + h)
                                   for h in ("reddit.com", "instagram.com", "tiktok.com")):
        return False
    tail = urlparse(url).path.rsplit("/", 1)[-1].lower()
    return "." in tail and tail.rsplit(".", 1)[-1] in MEDIA_EXTS


def direct_fetch(url: str, tmp: Path):
    """Télécharge un média direct (ex. image de commentaire Instagram) via urllib."""
    host = (urlparse(url).hostname or "").lower()
    safe = url.split("?")[0]
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if "tiktok" in host or "byteimg" in host or "pstatp" in host:
        headers["Referer"] = "https://www.tiktok.com/"
    elif "cdninstagram" in host or "fbcdn" in host:
        headers["Referer"] = "https://www.instagram.com/"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(MAX_DIRECT_BYTES + 1)
            ctype = (resp.headers.get_content_type() or "").lower()
    except Exception as exc:  # noqa: BLE001 - network layer
        log(f"DIRECT FAIL {safe} {exc}")
        return _FetchResult(1, str(exc)), []
    if len(data) > MAX_DIRECT_BYTES:
        log(f"DIRECT FAIL too large {safe}")
        return _FetchResult(1, "file too large"), []
    if not data:
        log(f"DIRECT FAIL empty {safe}")
        return _FetchResult(1, "empty response"), []
    tail = urlparse(url).path.rsplit("/", 1)[-1].lower()
    ext = ""
    if "." in tail and tail.rsplit(".", 1)[-1] in MEDIA_EXTS:
        ext = "." + tail.rsplit(".", 1)[-1]
    # Certains CDN servent `~tplv-...image` : l'extension ne dit rien sur le
    # format réel, on se fie donc au Content-Type.
    if not ext or ext == ".image":
        ext = CONTENT_EXTS.get(ctype, "")
    if not ext:
        log(f"DIRECT FAIL unknown type {ctype} {safe}")
        return _FetchResult(1, f"unknown content type {ctype}"), []
    path = tmp / ("direct" + ext)
    path.write_bytes(data)
    log(f"DIRECT OK {len(data)} bytes {ext} {safe}")
    return None, [path]


def gallery_fetch(url: str, tmp: Path, photos_only: bool = False):
    """Chemin historique : gallery-dl, pour les images et les autres sites.

    `photos_only` réserve la vidéo à yt-dlp (un tweet peut être une galerie
    mixte photos + vidéo) : gallery-dl ne télécharge alors que les photos.
    """
    cmd = [GDL, "--no-mtime", "--directory", str(tmp)]
    if photos_only and is_x(url):
        # Option de l'extracteur twitter : sans elle, gallery-dl télécharge
        # aussi la vidéo, sans piste audio.
        cmd += ["-o", "extractor.twitter.videos=false"]
    if COOKIES_STORE and ("instagram.com" in url or is_x(url)) and Path(COOKIES_STORE).exists():
        cmd += ["--cookies", COOKIES_STORE]
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    got = sorted([p for p in tmp.rglob("*") if p.is_file()])
    return res, got


# yt-dlp sur un tweet photo seule : sortie non nulle et ce message, attendu.
# Ce n'est pas un échec (gallery-dl fournit les photos) : pas de ligne FAIL.
YTDLP_NO_VIDEO = re.compile(
    r"No video could be found in this tweet|Media #\d+ is not a video",
    re.IGNORECASE)


def ytdlp_no_video(res) -> bool:
    return bool(res is not None and YTDLP_NO_VIDEO.search(res.stderr or ""))


def fetch_x(url: str, tmp: Path):
    """X : un tweet porte une image, une vidéo, ou une galerie mixte (les deux).

    - yt-dlp télécharge les vidéos et GIF, avec le son, et convertit les MP4
      muets en .gif. Son extracteur Twitter ignore les photos (`type != photo`),
      donc une galerie mixte ne rendrait que la vidéo.
    - gallery-dl, avec `extractor.twitter.videos=false`, télécharge les photos
      seules : celles d'un post image seule comme celles d'une galerie mixte.
    Les deux passent et les fichiers sont fusionnés ; un échec de l'un n'empêche
    pas l'autre de fournir ses médias.
    Vérifié le 2026-11-21 sur trois posts réels : vidéo H.264+AAC, GIF MP4, image JPG.
    """
    got: list[Path] = []
    res_fail = None
    if Path(YTDLP).exists() or shutil.which("yt-dlp"):
        cmd = [YTDLP, "-f", "bv*+ba/b", "--no-warnings", "--no-mtime",
               "--no-playlist", "-o", str(tmp / "x.%(ext)s"), url]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"YTDLP FAIL {url} {exc}")
            res = None
        if res is not None and res.returncode == 0:
            videos = sorted([p for p in tmp.rglob("*") if p.is_file()])
            if videos:
                for p in list(videos):
                    if p.suffix.lower() == ".mp4" and not has_audio(p):
                        converted = convert_to_gif(p)
                        if converted != p:
                            videos[videos.index(p)] = converted
                got.extend(videos)
            else:
                log(f"YTDLP empty {url}")
        elif res is not None:
            if not ytdlp_no_video(res):
                log(f"YTDLP FAIL {url} {res.stderr.strip()[-300:]}")
                res_fail = res
    photos = tmp / "photos"
    photos.mkdir(parents=True, exist_ok=True)
    res_gallery, images = gallery_fetch(url, photos, photos_only=True)
    got.extend(images)
    if got:
        return None, got
    return res_fail or res_gallery, []


# ---------------------------------------------------------------- renaming
# Noms encore « machine » produits par l'ingestion. Un nom déjà descriptif ne
# correspond à aucun motif : il n'est jamais repris, sans fichier d'état.
MACHINE_PATTERNS = [
    re.compile(r"^\d{8}-\d{6}-"),                       # memedl horodatage
    re.compile(r"^[A-Za-z0-9_]{11,20}\.(jpg|jpeg|png|webp)$"),  # Instagram / X
    re.compile(r"^\d{6,}_\d+_\d+_n\.(jpg|jpeg|png)$"),         # Facebook
    re.compile(r"^(image|unnamed|screenshot|img_\d+)\."),      # générique
]
STOP = {"the", "a", "an", "and", "of", "to", "in", "is", "it", "you", "your", "that", "this",
        "le", "la", "les", "un", "une", "des", "de", "du", "et", "au", "aux", "ce", "cette",
        "je", "tu", "il", "elle", "on", "nous", "vous", "ils", "est", "sont", "pas", "que",
        "qui", "pour", "avec", "dans", "sur", "mon", "ma", "mes", "l", "d", "j", "n", "s",
        "t", "m", "c", "y", "qu", "i", "my", "me", "we", "he", "she", "they", "was", "are",
        "be", "have", "has", "not", "there", "their"}
OCR_MIN_CONF = 65.0
OCR_MIN_WORDS = 4


def is_machine_name(name: str) -> bool:
    low = name.lower()
    return any(p.match(name) or p.match(low) for p in MACHINE_PATTERNS)


def slugify(raw: str, max_words: int = 7, max_chars: int = 60) -> str:
    s = unicodedata.normalize("NFKD", raw or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("'", "-").replace("\u2019", "-")
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w and len(w) > 1]
    while words and words[0] in STOP:
        words.pop(0)
    out = []
    for w in words:
        if len(out) >= max_words or len("-".join(out + [w])) > max_chars:
            break
        out.append(w)
    return "-".join(out)


def ocr_text(path: Path) -> tuple[str, float, int]:
    """Texte + confiance moyenne. Seule la confiance juge : un meme illisible
    produit du bruit qui ressemble à des mots (mesuré 0 mot au-dessus du seuil)."""
    try:
        r = subprocess.run(["tesseract", str(path), "stdout", "-l", "eng+fra", "--psm", "3", "tsv"],
                           capture_output=True, text=True, timeout=90)
    except Exception:
        return "", 0.0, 0
    words, confs = [], []
    for line in r.stdout.splitlines()[1:]:
        c = line.split("\t")
        if len(c) >= 12 and c[11].strip():
            w = c[11].strip()
            try:
                cf = float(c[10])
            except ValueError:
                continue
            if len(w) > 1 and re.fullmatch(r"[A-Za-zÀ-ÿ'\u2019\-]+", w):
                words.append(w)
                confs.append(cf)
    return (" ".join(words), (sum(confs) / len(confs) if confs else 0.0), len(words))


def _gw_req(url: str, data: bytes | None = None,
            headers: dict[str, str] | None = None) -> urllib.request.Request:
    hdrs = dict(headers or {})
    if GATEWAY_API_KEY:
        hdrs.setdefault("Authorization", f"Bearer {GATEWAY_API_KEY}")
    return urllib.request.Request(url, data=data, headers=hdrs)


def vision_available() -> bool:
    """Ne jamais envoyer de requête vers un ID que le routeur ne sert plus :
    c'est exactement ce qui a créé la boucle de 404 sur la BC-250 (19/11/2026)."""
    if NO_VISION:
        return False
    try:
        with urllib.request.urlopen(_gw_req(f"{GATEWAY}/v1/models"), timeout=10) as r:
            ids = [m.get("id") for m in json.load(r).get("data", [])]
        return VL_MODEL in ids
    except Exception as exc:
        log(f"VISION models cache indisponible: {exc}")
        return False


def card_state() -> tuple[bool, str]:
    """(libre, raison) : une requête en cours interdit une passe vision."""
    try:
        with urllib.request.urlopen(_gw_req(f"{GATEWAY}/admin/status"), timeout=10) as r:
            status = json.load(r)
    except Exception as exc:
        log(f"card_state: passerelle indisponible ({exc})")
        return False, "gateway-indisponible"
    if int(status.get("active_requests", 0)) > 0:
        return False, "requete-en-cours"
    if status.get("state") in {"waking", "sleeping"}:
        return False, "demarrage-en-cours"
    try:
        with urllib.request.urlopen(_gw_req(f"{GATEWAY}/v1/models"), timeout=10) as r:
            loaded = [m.get("id") for m in json.load(r).get("data", [])
                      if (m.get("status") or {}).get("value") == "loaded"]
    except Exception as exc:
        log(f"card_state: catalogue modeles indisponible ({exc})")
        return False, "gateway-indisponible"
    if loaded and VL_MODEL not in loaded:
        return False, "modele-occupe"
    return True, "libre"


def offpeak_deferral(exc: urllib.error.HTTPError) -> bool:
    """503 du gateway = report planifié hors heures creuses, pas une panne.

    Le gateway BC-250 répond `{"error":{"type":"off_peak_deferred",...}}` quand
    un appel basse priorité arrive en journée. On ne le compte pas comme un
    échec de renommage (pas d'alerte, pas d'essai `unnameable` brûlé).
    """
    try:
        body = exc.read(2048).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return False
    return "off_peak_deferred" in body or "outside_off_peak" in body


def vision_slug(path: Path) -> str:
    import base64
    small = path
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        if max(im.size) > 768:
            im.thumbnail((768, 768))
        small = Path("/tmp/memedl-vlm.jpg")
        im.save(small, quality=90)
    except Exception:
        pass
    b64 = base64.b64encode(small.read_bytes()).decode()
    prompt = ("Transcris mot pour mot le texte visible sur cette image, en minuscules avec des "
              "tirets entre les mots, 3 à 8 mots, sans rien d'autre. S'il n'y a AUCUN texte, "
              "réponds seulement par une description de 3 à 6 mots en minuscules avec des tirets.")
    payload = {
        "model": VL_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}],
        "max_tokens": 80, "temperature": 0, "stream": False,
    }
    req = _gw_req(VL_URL, data=json.dumps(payload).encode(),
                  headers={"content-type": "application/json",
                           "User-Agent": "memedl/1.0"})
    with urllib.request.urlopen(req, timeout=420) as r:
        d = json.load(r)
    return d["choices"][0]["message"]["content"].strip()


def time_part(name: str, fallback_path: Path | None = None) -> str:
    """HH-MM en heure de Paris, depuis le nom machine (UTC) ou le mtime."""
    m = re.match(r"^(\d{8})-(\d{2})(\d{2})\d{2}-", name)
    if m:
        try:
            dt = (datetime.strptime(m.group(1) + m.group(2) + m.group(3), "%Y%m%d%H%M")
                  .replace(tzinfo=timezone.utc).astimezone(PARIS))
            return dt.strftime("%H-%M")
        except ValueError:
            pass
    if fallback_path is not None:
        try:
            return datetime.fromtimestamp(fallback_path.stat().st_mtime, PARIS).strftime("%H-%M")
        except OSError:
            pass
    return datetime.now(PARIS).strftime("%H-%M")


def box_time(folder: Path) -> None:
    """Garde la date du dossier dans Explorer après un renommage de fichier."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", folder.name)
    if not m:
        return
    try:
        ts = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, 0).timestamp()
        os.utime(folder, (ts, ts))
    except (OSError, ValueError):
        pass


def pending_files(limit: int, include_unnameable: bool = False) -> list[Path]:
    """Candidats au renommage, triés, sans toucher aux dossiers .tmp/cachés.

    Les images marquées inexploitables après UNNAMEABLE_LIMIT échecs sont
    exclues de la passe auto ; un /rename manuel les réintègre.
    """
    skip = set() if include_unnameable else {
        name for name, count in UNNAMEABLE.items() if count >= UNNAMEABLE_LIMIT
    }
    return sorted([p for p in DIR.rglob("*")
                   if p.is_file() and not p.name.startswith(".")
                   and ".tmp" not in p.relative_to(DIR).parts
                   and "_doublons" not in p.relative_to(DIR).parts
                   and p.suffix.lower() in IMG_EXT
                   and p.name not in skip
                   and is_machine_name(p.name)], key=lambda p: p.as_posix())[:limit]


def rename_pending(max_files: int = MAX_RENAME,
                   include_unnameable: bool = False) -> tuple[int, int]:
    """Renomme les noms machine. Le préfixe est le JOUR D'ENVOI du lien ntfy."""
    todo = pending_files(max_files, include_unnameable=include_unnameable)
    if not todo:
        log("rename: rien a faire")
        return 0, 0
    log(f"rename: {len(todo)} image(s) a traiter")
    use_vision = vision_available()
    vision_unavailable = not NO_VISION and not use_vision
    if not use_vision:
        log("rename: passe vision desactivee (modele absent) - OCR seul")
    done = failed = 0
    abandoned: list[str] = []
    offpeak = False
    taken: set[str] = set()
    try:
        from PIL import Image  # noqa: F401  # vérifie Pillow avant OCR/vision
    except Exception as exc:
        log(f"rename: Pillow absent ({exc})")
        return 0, len(todo)
    for path in todo:
        taken = {q.name for q in path.parent.iterdir() if q.is_file()}
        try:
            txt, conf, nwords = ocr_text(path)
            base = slugify(txt) if (conf >= OCR_MIN_CONF and nwords >= OCR_MIN_WORDS) else ""
            vision_tried = False
            vision_skip = "desactivee" if NO_VISION else "modele absent ou passerelle indisponible"
            if not base and use_vision:
                # La carte peut être prise entre deux images : on revérifie
                # avant chaque requête, pas une seule fois au début du lot.
                free, reason = card_state()
                if not free:
                    log(f"rename: carte devenue indisponible ({reason}) - vision arretee")
                    use_vision = False
                    vision_skip = reason
                else:
                    try:
                        vision_tried = True
                        base = slugify(vision_slug(path))
                    except urllib.error.HTTPError as exc:
                        if exc.code >= 500:
                            note_vision_5xx()
                        if exc.code == 503 and offpeak_deferral(exc):
                            offpeak = True
                            log(f"rename: vision differee hors heures creuses - lot reporte avant {path.name}")
                            break
                        raise
            if not base:
                if not vision_tried and not NO_VISION:
                    # La vision n'a pas rendu de réponse (carte occupée,
                    # passerelle en panne, modèle absent) : ne pas brûler un
                    # essai « aucun nom exploitable » pour autant. L'image
                    # reste candidate et sera retentée à la passe suivante.
                    # Modèle absent/passerelle indisponible dès le début du
                    # lot : le report n'est pas un échec de renommage (pas de
                    # STATS["rename_failed"] ni d'alerte ntfy).
                    if not vision_unavailable:
                        failed += 1
                    log(f"rename REPORTE {path.name}: vision non consultee ({vision_skip})")
                    continue
                failed += 1
                n = UNNAMEABLE.get(path.name, 0) + 1
                UNNAMEABLE[path.name] = n
                if n >= UNNAMEABLE_LIMIT:
                    abandoned.append(path.name)
                    log(f"rename ECHEC {path.name}: aucun nom exploitable - ignore apres {n} essais")
                else:
                    log(f"rename ECHEC {path.name}: aucun nom exploitable ({n}/{UNNAMEABLE_LIMIT})")
                continue
            day = sent_date(path.name, path)
            hhmm = time_part(path.name, path)
            ext = path.suffix.lower().replace(".jpeg", ".jpg")
            new = f"{day}-{hhmm}-{base}{ext}"
            n = 2
            while new in taken:
                new = f"{day}-{hhmm}-{base}-{n}{ext}"
                n += 1
            path.rename(path.parent / new)
            reindex_after_rename(path, path.parent / new)
            box_time(path.parent)
            SENT_DATES[new] = day
            SENT_DATES.pop(path.name, None)
            UNNAMEABLE.pop(path.name, None)
            taken.add(new)
            done += 1
            log(f"rename {path.name} -> {new}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log(f"rename ECHEC {path.name}: {str(exc)[:160]}")
    save_sent_dates()
    save_unnameable()
    STATS["unnameable"] = len(UNNAMEABLE)
    STATS["renamed"] += done
    STATS["rename_failed"] += failed
    log(f"=== {done} renomme(s), {failed} echec(s)")
    if abandoned:
        send_alert(
            f"MemeDL: {len(abandoned)} image(s) impossible(s) a nommer, "
            f"ignoree(s) apres {UNNAMEABLE_LIMIT} essais. Commande /rename pour relancer.",
            force=True)
    elif failed and not offpeak:
        send_alert(
            f"MemeDL: renommage en echec ({failed} echec(s), {done} renomme(s)). "
            f"Vision 5xx: {STATS['vision_5xx']}, backoff {STATS['vision_backoff_s']}s.")
    return done, failed


def worker() -> None:
    HASHES_READY.wait()
    while True:
        with QLOCK:
            job = QUEUE.pop(0) if QUEUE else None
        if not job:
            time.sleep(0.5)
            continue
        url, tag, when = job
        STATS["running"] = url
        stamp = time.strftime("%Y%m%d-%H%M%S")
        day = when or datetime.now().strftime("%Y-%m-%d")
        prefix = f"{stamp}-{tag}"
        tmp = DIR.parent / ".tmp" / stamp
        tmp.mkdir(parents=True, exist_ok=True)
        log(f"fetch {url}")
        try:
            if is_x(url):
                res, got = fetch_x(url, tmp)
            elif is_direct_media(url):
                res, got = direct_fetch(url, tmp)
            else:
                res, got = gallery_fetch(url, tmp)
            failed = (res is not None and res.returncode != 0) or not got
            if failed:
                STATS["fail"] += 1
                reason = (res.stderr.strip()[-400:] if res is not None else "") or "no media returned"
                log(f"FAIL {reason}")
                if is_instagram(url):
                    notify_instagram_failure(reason)
            else:
                kept = 0
                for i, src in enumerate(got, 1):
                    if src.suffix.lower() == ".webp":
                        src = convert_webp(src)
                    dest = place_media(src, day, prefix, i)
                    if dest is None:
                        continue
                    SENT_DATES[dest.name] = day
                    kept += 1
                    if XBB_URL:
                        upload_to_xbb(dest)
                save_sent_dates()
                STATS["ok"] += 1
                remember(url)
                log(f"OK {kept}/{len(got)} file(s) {url} -> {day}/")
        except subprocess.TimeoutExpired:
            STATS["fail"] += 1
            log("FAIL timeout " + url)
            if is_instagram(url):
                notify_instagram_failure("timeout")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            STATS["running"] = None


PAGE = """<!doctype html><meta charset=utf-8><title>memes</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
body{{font:15px/1.4 system-ui,sans-serif;margin:0;padding:16px;background:#111;color:#eee}}
h1{{font-size:18px;margin:0 0 12px}} .g{{display:grid;gap:10px;grid-template-columns:repeat(auto-fill,minmax(180px,1fr))}}
a{{color:#8cf}} figure{{margin:0}} img{{width:100%;border-radius:8px;display:block;background:#222}}
figcaption{{font-size:11px;color:#888;word-break:break-all}}
</style>
<h1>{n} files &middot; {ok} ok / {fail} failed &middot; {renamed} renamed</h1>
<div class=g>{items}</div>"""


COOKIES_PAGE = """<!doctype html><html lang=fr><head><meta charset=utf-8>
<title>MemeDL — cookies</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
body{font:15px/1.4 system-ui,sans-serif;margin:0;padding:16px;background:#111;color:#eee;max-width:900px}
h1{font-size:18px;margin:0 0 12px} h2{font-size:15px;margin:20px 0 8px}
a{color:#8cf}
textarea{width:100%;box-sizing:border-box;min-height:160px;background:#1a1a1a;color:#eee;border:1px solid #333;border-radius:8px;padding:8px;font:13px/1.4 ui-monospace,monospace}
select,button{font:inherit;background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 10px}
button{cursor:pointer} button:disabled{opacity:.5;cursor:default}
label{display:block;margin:10px 0 4px}
.muted{color:#888;font-size:13px}
.msg{padding:8px 10px;border-radius:6px;margin:0 0 12px;word-break:break-word}
.ok{background:#143;color:#9f9} .err{background:#411;color:#f99}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #222;word-break:break-all}
th{color:#888;font-weight:600}
nav{margin:0 0 12px;font-size:13px} nav a{margin-right:12px}
</style></head><body>
<nav><a href="__GALLERY_HREF__">Galerie</a>__DOWNLOAD_LINK__</nav>
<h1>Cookies Instagram</h1>
__MESSAGE_HTML__
<form method=post action="__FORM_ACTION__">
<label for=curl>Coller ici la commande curl</label>
<textarea id=curl name=curl rows=10 placeholder="curl 'https://www.instagram.com/...' -H 'cookie: ...'" autocomplete=off spellcheck=false></textarea>
<label for=site>Site</label>
<select id=site name=site>__SITE_OPTIONS__</select>
<p><button type=submit>Enregistrer</button></p>
</form>
<h2>État enregistré</h2>
<p class=muted>Dernière mise à jour : __UPDATED__ &middot; __COUNT__ cookie(s) &middot; domaine(s) : __DOMAINS__</p>
__STATE_HTML__
<h2>Tester la session</h2>
<p><button type=button id=test-btn>Tester la session Instagram</button></p>
<p id=test-result class=muted></p>
<script>
(function () {
  var btn = document.getElementById('test-btn');
  var out = document.getElementById('test-result');
  btn.addEventListener('click', function () {
    btn.disabled = true;
    out.textContent = 'Vérification en cours…';
    fetch('__TEST_JS_PATH__', {method: 'POST', credentials: 'same-origin'})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        out.textContent = (j.ok ? 'OK — ' : 'Échec — ') + (j.message || '');
      })
      .catch(function () { out.textContent = 'Erreur réseau'; })
      .finally(function () { btn.disabled = false; });
  });
})();
</script>
</body></html>"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Empeche urllib de suivre les redirections (sonde de session)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _format_cookie_expiry(expires: int) -> str:
    if expires <= 0:
        return "session"
    try:
        return datetime.fromtimestamp(expires, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "invalide"


def _read_netscape_entries(path):
    """Lit un cookies.txt Netscape. Retourne (entrees, mtime_iso).

    Chaque entree est un dict interne name/domain/expires/value. Les valeurs ne
    doivent jamais sortir de ce module (ni log, ni HTML).
    """
    entries = []
    if not path:
        return entries, None
    path_str = os.fspath(path)
    try:
        st = os.stat(path_str)
    except OSError:
        return entries, None
    try:
        updated = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        updated = None
    try:
        raw = Path(path_str).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries, updated
    for line in raw.splitlines():
        line = line.rstrip("\r\n")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _include, _cpath, _secure, expires_raw, name, value = parts[:7]
        domain = domain.strip()
        name = name.strip()
        if not domain or not name:
            continue
        try:
            expires = int(expires_raw.strip())
        except ValueError:
            continue
        if expires < 0:
            continue
        entries.append({"name": name, "domain": domain, "expires": expires, "value": value})
    return entries, updated


def read_cookies_state(path=None) -> dict:
    """Etat affichable du fichier cookies, sans aucune valeur de cookie."""
    if path is None:
        path = COOKIES_STORE
    configured = bool(str(path or "").strip())
    entries, updated = _read_netscape_entries(path) if configured else ([], None)
    exists = configured and os.path.isfile(os.fspath(path))
    return {
        "configured": configured,
        "exists": exists,
        "updated": updated,
        "count": len(entries),
        "domains": sorted({e["domain"] for e in entries}),
        "cookies": [
            {"name": e["name"], "domain": e["domain"],
             "expiry": _format_cookie_expiry(e["expires"])}
            for e in entries
        ],
    }


def probe_instagram_session(path=None, timeout: float = COOKIES_TEST_TIMEOUT):
    """Sonde la session Instagram avec le cookies.txt configure.

    Retourne (ok, message) sans jamais exposer de valeur de cookie. Le test
    reseau est borne par timeout; les tests unitaires mockent cette fonction.
    """
    if path is None:
        path = COOKIES_STORE
    if not str(path or "").strip():
        return False, "aucun fichier cookies configuré"
    entries, _ = _read_netscape_entries(path)
    pairs = []
    for entry in entries:
        dom = entry["domain"].lstrip(".").lower()
        if dom == "instagram.com" or dom.endswith(".instagram.com"):
            name = entry["name"]
            value = entry["value"]
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name + value):
                continue
            pairs.append(f"{name}={value}")
    if not pairs:
        return False, "aucun cookie Instagram enregistré"
    req = urllib.request.Request(
        "https://www.instagram.com/accounts/edit/",
        headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
            "Accept-Encoding": "identity",
            "Cookie": "; ".join(pairs),
        },
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = (resp.geturl() or "").lower()
            body = resp.read(256 * 1024).lower()
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        code = exc.code
        headers = exc.headers
        try:
            location = (headers.get("Location") or "") if headers else ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if 300 <= code < 400:
            if "login" in location.lower():
                return False, "session invalide (redirection vers la connexion Instagram)"
            return False, f"redirection inattendue (HTTP {code})"
        if code in (401, 403):
            return False, f"session refusée (HTTP {code})"
        return False, f"réponse inattendue (HTTP {code})"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None)
        detail = str(reason if reason is not None else exc)[:120]
        return False, f"vérification impossible ({detail})"
    if "/accounts/login" in final_url:
        return False, "session invalide (page de connexion Instagram)"
    if b"loginform" in body:
        return False, "session invalide (page de connexion Instagram)"
    if status == 200:
        return True, "session Instagram valide"
    return False, f"réponse inattendue (HTTP {status})"


class H(BaseHTTPRequestHandler):
    server_version = "memedl/1.0"

    def _send(self, code: int, body: bytes, ctype="text/plain; charset=utf-8",
              headers=None, cors: bool = True) -> None:
        cookies_path = self._is_cookies_path(urlparse(self.path).path)
        out_headers = dict(headers or {})
        if cookies_path:
            # Toute reponse /cookies* : pas de CORS, pas de cache, pas de referer.
            for name, value in COOKIES_HEADERS.items():
                out_headers.setdefault(name, value)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cors and not cookies_path:
            self.send_header("Access-Control-Allow-Origin", "*")
        for name, value in out_headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _is_cookies_path(path: str) -> bool:
        return path in ("/cookies", "/cookies.txt") or path.startswith("/cookies/")

    def do_OPTIONS(self) -> None:
        u = urlparse(self.path)
        if self._is_cookies_path(u.path):
            self.send_response(204)
            for name, value in COOKIES_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-Token, Content-Type, X-Sent-At")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.end_headers()

    def _auth_ok(self) -> bool:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if q.get("token", [""])[0] == TOKEN:
            return True
        return self.headers.get("X-Token") == TOKEN

    def _cookies_auth_ok(self) -> bool:
        """Auth de /cookies: token ou bypass explicite MEMEDL_COOKIES_NO_AUTH.

        Le bypass ne s'applique JAMAIS aux autres routes ni au telechargement.
        """
        return bool(COOKIES_NO_AUTH) or self._auth_ok()

    def _send_cookies(self, code: int, body: bytes,
                      ctype="text/html; charset=utf-8", extra=None) -> None:
        headers = dict(COOKIES_HEADERS)
        if extra:
            headers.update(extra)
        # Jamais de CORS sur /cookies* : le navigateur ne doit pas pouvoir lire
        # les noms/domaines/expirations ni le resultat de la sonde depuis un
        # autre site.
        self._send(code, body, ctype, headers, cors=False)

    @staticmethod
    def _parse_url_authority(value: str):
        try:
            parts = urlsplit(value)
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        return parts.hostname.lower(), port

    @staticmethod
    def _parse_host_header(value: str):
        if not value:
            return None
        try:
            parts = urlsplit("//" + value)
        except ValueError:
            return None
        if not parts.hostname:
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        return parts.hostname.lower(), port

    def _cookies_same_origin(self) -> bool:
        """Refuse les POST /cookies cross-origin quand le bypass NO_AUTH agit.

        Un navigateur envoie toujours Sec-Fetch-Site et/ou Origin sur une
        requete cross-origin; sans ces en-tetes (curl, client Python), la
        requete reste acceptee. Les requetes authentifiees par token ne
        passent pas par ce controle.
        """
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        if not origin and not referer:
            return True
        host = self._parse_host_header((self.headers.get("Host") or "").strip())
        if host is None:
            return False
        for raw in (origin, referer):
            if not raw:
                continue
            if raw.lower() == "null":
                return False
            parsed = self._parse_url_authority(raw)
            if parsed is None or parsed[0] != host[0]:
                return False
            if parsed[1] is not None and host[1] is not None and parsed[1] != host[1]:
                return False
        return True

    def _token_query(self) -> str:
        if not self._auth_ok():
            return ""
        return "?token=" + quote(TOKEN, safe="")

    def _cookies_page_html(self, message: str = "", kind: str = "ok") -> bytes:
        state = read_cookies_state(COOKIES_STORE)
        token_qs = self._token_query()
        gallery_href = "/" + token_qs
        download_link = ""
        if self._auth_ok() and COOKIES_STORE:
            href = html.escape("/cookies/download" + token_qs, quote=True)
            download_link = f' <a href="{href}">Télécharger cookies.txt</a>'
        message_html = ""
        if message:
            cls = "ok" if kind == "ok" else "err"
            message_html = f'<p class="msg {cls}">{html.escape(message)}</p>'
        site_options = "".join(
            f'<option value="{html.escape(name, quote=True)}"'
            f'{" selected" if name == "instagram" else ""}>{html.escape(name)}</option>'
            for name in COOKIE_SITES
        )
        if not state["configured"]:
            state_html = ('<p class="muted">Aucun fichier cookies configuré '
                          '(MEMEDL_COOKIES_STORE ou MEMEDL_COOKIES).</p>')
        elif not state["cookies"]:
            state_html = '<p class="muted">Aucun cookie enregistré.</p>'
        else:
            rows = "".join(
                f'<tr><td>{html.escape(c["name"])}</td>'
                f'<td>{html.escape(c["domain"])}</td>'
                f'<td>{html.escape(c["expiry"])}</td></tr>'
                for c in state["cookies"]
            )
            state_html = ('<table><thead><tr><th>Nom</th><th>Domaine</th>'
                          '<th>Expiration</th></tr></thead>'
                          f'<tbody>{rows}</tbody></table>')
        updated = html.escape(state["updated"] or "fichier absent")
        domains = html.escape(", ".join(state["domains"]) or "—")
        page = (COOKIES_PAGE
                .replace("__GALLERY_HREF__", html.escape(gallery_href, quote=True))
                .replace("__DOWNLOAD_LINK__", download_link)
                .replace("__MESSAGE_HTML__", message_html)
                .replace("__FORM_ACTION__", html.escape("/cookies" + token_qs, quote=True))
                .replace("__SITE_OPTIONS__", site_options)
                .replace("__UPDATED__", updated)
                .replace("__COUNT__", str(state["count"]))
                .replace("__DOMAINS__", domains)
                .replace("__STATE_HTML__", state_html)
                .replace("__TEST_JS_PATH__", "/cookies/test" + token_qs))
        return page.encode("utf-8")

    def _handle_cookies_download(self) -> None:
        # Toujours token obligatoire, meme quand MEMEDL_COOKIES_NO_AUTH=1.
        if not self._auth_ok():
            return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
        if not str(COOKIES_STORE or "").strip():
            return self._send_cookies(404, b"cookies store not configured\n",
                                      "text/plain; charset=utf-8")
        try:
            data = Path(COOKIES_STORE).read_bytes()
        except FileNotFoundError:
            return self._send_cookies(404, b"not found\n", "text/plain; charset=utf-8")
        except OSError:
            return self._send_cookies(500, b"read error\n", "text/plain; charset=utf-8")
        return self._send_cookies(
            200, data, "text/plain; charset=utf-8",
            {"Content-Disposition": 'attachment; filename="cookies.txt"'})

    def _drain_post_body(self, max_bytes: int) -> None:
        """Consomme le corps borne avant un 403 anticipe.

        Sans cela, fermer la socket HTTP/1.0 avec des octets non lus provoque
        un RST TCP sous Windows (WinError 10053) cote client, qui peut perdre
        la reponse 403 au lieu de la lire proprement.
        """
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "":
            return
        try:
            n = int(raw_len)
        except (TypeError, ValueError):
            return
        if n <= 0:
            return
        if n > max_bytes:
            self.close_connection = True
            return
        remaining = n
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)

    def _read_post_body(self, max_bytes: int):
        """Lit le corps avec plafond. Retourne (donnees|None, code, erreur)."""
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "":
            return b"", 200, ""
        try:
            n = int(raw_len)
        except (TypeError, ValueError):
            return None, 400, "longueur de requête invalide"
        if n < 0:
            return None, 400, "longueur de requête invalide"
        if n > max_bytes:
            self.close_connection = True
            return None, 413, "requête trop volumineuse"
        data = self.rfile.read(n) if n else b""
        if len(data) > max_bytes:
            self.close_connection = True
            return None, 413, "requête trop volumineuse"
        return data, 200, ""

    def _handle_cookies_save(self) -> None:
        data, code, err = self._read_post_body(MAX_COOKIES_POST)
        if data is None:
            return self._send_cookies(code, self._cookies_page_html(err, "err"))
        raw = data.decode("utf-8", "replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        curl_text = ""
        site = "instagram"
        if "json" in ctype:
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                return self._send_cookies(
                    400, self._cookies_page_html("Corps JSON invalide.", "err"))
            if not isinstance(payload, dict):
                return self._send_cookies(
                    400, self._cookies_page_html("Corps JSON invalide.", "err"))
            curl_text = payload.get("curl") or payload.get("command") or ""
            if not isinstance(curl_text, str):
                curl_text = ""
            site = payload.get("site") or "instagram"
        elif "form" in ctype or not ctype.strip():
            if raw:
                fields = parse_qs(raw, keep_blank_values=True)
                curl_text = fields.get("curl", fields.get("command", [""]))[0]
                site = fields.get("site", ["instagram"])[0] or "instagram"
        else:
            return self._send_cookies(
                400, self._cookies_page_html("Type de contenu non pris en charge.", "err"))
        site = str(site).strip().lower()[:40] or "instagram"
        domain = COOKIE_SITES.get(site)
        if domain is None:
            available = ", ".join(sorted(COOKIE_SITES))
            return self._send_cookies(
                400, self._cookies_page_html(
                    f"Site inconnu : {site}. Sites disponibles : {available}.", "err"))
        if not str(COOKIES_STORE or "").strip():
            return self._send_cookies(
                500, self._cookies_page_html(
                    "Aucun fichier cookies configuré (MEMEDL_COOKIES_STORE ou MEMEDL_COOKIES).",
                    "err"))
        try:
            summary = cookies_store.write_curl_cookies(
                curl_text, COOKIES_STORE, domains=domain, allow_missing_url=True)
        except cookies_store.CookieInputTooLarge as exc:
            log("cookies: save FAIL (trop volumineux)")
            return self._send_cookies(
                413, self._cookies_page_html(f"Commande curl trop volumineuse : {exc}", "err"))
        except cookies_store.CookieStoreError as exc:
            log(f"cookies: save FAIL ({type(exc).__name__})")
            return self._send_cookies(
                400, self._cookies_page_html(f"Commande curl invalide : {exc}", "err"))
        except OSError as exc:
            log("cookies: save FAIL (OSError)")
            return self._send_cookies(
                500, self._cookies_page_html(f"Écriture impossible : {exc}", "err"))
        names = ", ".join(summary.names)
        log(f"cookies: save OK {summary.cookie_count} cookie(s) domaine={summary.domain}")
        message = (f"Enregistré : {summary.cookie_count} cookie(s) pour {summary.domain}"
                   + (f" ({names})" if names else ""))
        return self._send_cookies(200, self._cookies_page_html(message, "ok"))

    def _handle_cookies_test(self) -> None:
        data, code, err = self._read_post_body(64 * 1024)
        if data is None:
            body = json.dumps({"ok": False, "message": err}).encode("utf-8")
            return self._send_cookies(code, body, "application/json; charset=utf-8")
        try:
            result = probe_instagram_session(COOKIES_STORE)
            ok, message = bool(result[0]), str(result[1])
        except Exception as exc:  # noqa: BLE001 - la sonde ne doit pas casser le serveur
            ok, message = False, f"vérification impossible ({type(exc).__name__})"
        log(f"cookies: test {'OK' if ok else 'FAIL'}")
        body = json.dumps({"ok": ok, "message": message}).encode("utf-8")
        return self._send_cookies(200, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/healthz":
            return self._send(200, json.dumps({"queue": len(QUEUE), **STATS,
                                               "hashes_ready": HASHES_READY.is_set()}).encode())
        if u.path in ("/cookies/download", "/cookies.txt"):
            return self._handle_cookies_download()
        if u.path == "/cookies":
            if not self._cookies_auth_ok():
                return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
            return self._send_cookies(200, self._cookies_page_html())
        if not self._auth_ok():
            return self._send(403, b"forbidden\n")
        if u.path == "/":
            all_files = [p for p in DIR.rglob("*")
                         if p.is_file() and not p.name.startswith(".")
                         and ".tmp" not in p.relative_to(DIR).parts
                         and "_doublons" not in p.relative_to(DIR).parts]
            files = sorted(all_files, key=lambda p: p.relative_to(DIR).as_posix(),
                           reverse=True)[:300]
            share = load_links()
            items = ""
            for p in files:
                rel = p.relative_to(DIR).as_posix()
                fq = f"/f/{quote(rel)}?token={TOKEN}"
                extra = (f'<br><a href="{share[p.name]}" target=_blank>share ↗</a>'
                         if p.name in share else "")
                items += (f'<figure><a href="{fq}"><img loading=lazy src="{fq}"></a>'
                          f"<figcaption>{rel}{extra}</figcaption></figure>")
            return self._send(200, PAGE.format(n=len(files), items=items,
                                               ok=STATS["ok"], fail=STATS["fail"],
                                               renamed=STATS["renamed"]).encode(),
                              "text/html; charset=utf-8")
        if u.path.startswith("/f/"):
            name = unquote(u.path[3:])
            target = (DIR / name).resolve()
            if (target == DIR.resolve() or DIR.resolve() not in target.parents
                    or not target.is_file()):
                return self._send(404, b"not found\n")
            ctype = "image/gif" if name.lower().endswith(".gif") else "image/jpeg"
            if name.lower().endswith((".mp4", ".webm")):
                ctype = "video/mp4"
            elif name.lower().endswith(".png"):
                ctype = "image/png"
            elif name.lower().endswith(".webp"):
                ctype = "image/webp"
            return self._send(200, target.read_bytes(), ctype)
        self._send(404, b"not found\n")

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path == "/cookies/test":
            if not self._cookies_auth_ok():
                self._drain_post_body(64 * 1024)
                return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
            if not self._auth_ok() and not self._cookies_same_origin():
                self._drain_post_body(64 * 1024)
                return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
            return self._handle_cookies_test()
        if u.path == "/cookies":
            if not self._cookies_auth_ok():
                self._drain_post_body(MAX_COOKIES_POST)
                return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
            if not self._auth_ok() and not self._cookies_same_origin():
                self._drain_post_body(MAX_COOKIES_POST)
                return self._send_cookies(403, b"forbidden\n", "text/plain; charset=utf-8")
            return self._handle_cookies_save()
        if not self._auth_ok():
            self._drain_post_body(64 * 1024)
            return self._send(403, b"forbidden\n")
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace").strip()
        # commandes ntfy : detection sur le corps BRUT, avant le parsing du
        # Content-Type (un raccourci iOS envoie form-urlencoded sans cle url).
        command = raw.split()[0].lower() if raw else ""
        if command in ("/help", "/status", "/rename", "/dedup-dry", "/dedup"):
            if command == "/help":
                return self._send(200, f"commandes: {COMMANDS}\n".encode())
            if command == "/status":
                return self._send(200, json.dumps({"queue": len(QUEUE), **STATS,
                                                   "hashes_ready": HASHES_READY.is_set()}).encode())
            if command in ("/dedup-dry", "/dedup"):
                groups, moved = dedup_existing(dry_run=(command == "/dedup-dry"))
                return self._send(200, f"dedup: {groups} doublon(s) vu(s), {moved} deplace(s)\n".encode())
            done, failed = rename_pending(include_unnameable=True)
            return self._send(200, f"rename: {done} ok, {failed} echec(s)\n".encode())
        if command.startswith("/"):
            return self._send(400, f"commande inconnue {command!r}; commandes: {COMMANDS}\n".encode())
        url = ""
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "json" in ctype:
            try:
                url = (json.loads(raw).get("url") or "").strip()
            except json.JSONDecodeError:
                url = ""
        elif "form" in ctype:
            url = (parse_qs(raw).get("url", [""])[0] or "").strip()
        else:
            url = raw
        when = (self.headers.get("X-Sent-At") or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", when):
            when = ""
        if not url:
            m = re.search(r"https?://\S+", raw)
            url = m.group(0) if m else ""
        if not re.match(r"^https?://", url):
            return self._send(400, b"need a http(s) url\n")
        if already_seen(url):
            return self._send(200, b"already have it\n")
        with QLOCK:
            QUEUE.append((url, slug(url), when))
        log(f"queued {url} (envoye le {when or 'inconnu'})")
        self._send(202, b"queued\n")

    def log_message(self, fmt, *args):
        pass


def backoff_delay() -> int:
    """Délai de la prochaine passe auto : RENAME_POLL, ou palier de backoff
    (300 -> 900 -> 3600 s, plafond BACKOFF_MAX) après des 5xx consécutifs."""
    n = STATS["vision_5xx"]
    if n <= 0:
        return RENAME_POLL
    return min(BACKOFF_STEPS[min(n, len(BACKOFF_STEPS)) - 1], BACKOFF_MAX)


def note_vision_5xx() -> int:
    """Enregistre un échec 5xx de vision_slug ; renvoie le délai de backoff."""
    STATS["vision_5xx"] += 1
    delay = backoff_delay()
    STATS["vision_backoff_s"] = delay
    log(f"vision: échec 5xx #{STATS['vision_5xx']} - prochaine passe dans {delay}s")
    return delay


def note_pass_clean() -> None:
    """Réinitialise le backoff : la passe s'est déroulée sans aucun 5xx."""
    if STATS["vision_5xx"]:
        log(f"vision: {STATS['vision_5xx']} échec(s) 5xx - backoff remis à zéro")
    STATS["vision_5xx"] = 0
    STATS["vision_backoff_s"] = 0


_VISION_DEFER_LOGGED = False


def rename_if_free() -> None:
    """Passe auto : rien si la carte est occupée, gros lot si elle est libre."""
    global _VISION_DEFER_LOGGED
    if not pending_files(1):
        return
    if not NO_VISION and not vision_available():
        if not _VISION_DEFER_LOGGED:
            log("renamer: vision indisponible (modele absent ou passerelle en panne) - passe reportee")
            _VISION_DEFER_LOGGED = True
        return
    _VISION_DEFER_LOGGED = False
    free, reason = card_state()
    if not free:
        log(f"renamer: carte indisponible ({reason}) - passe reportee")
        return
    rename_pending(max_files=RENAME_BATCH)


def renamer_pass() -> int:
    """Une itération de surveillance : dort selon le backoff courant, exécute
    une passe, puis réinitialise le backoff si la passe n'a vu aucun 5xx.
    Renvoie le délai dormi."""
    delay = backoff_delay()
    if STATS["vision_5xx"]:
        STATS["vision_backoff_s"] = delay
    time.sleep(delay)
    before = STATS["vision_5xx"]
    try:
        rename_if_free()
    except Exception as exc:  # noqa: BLE001
        log(f"renamer: {str(exc)[:160]}")
    if STATS["vision_5xx"] == before:
        note_pass_clean()
    return delay


def renamer() -> None:
    """Surveillance en arrière-plan : une transcription vision peut prendre
    des minutes, elle ne doit jamais bloquer la file de téléchargements."""
    HASHES_READY.wait()
    while True:
        renamer_pass()


def warm_hashes() -> None:
    """Construit l'index des doublons sans retarder le serveur HTTP."""
    try:
        load_hashes()
    except Exception as exc:  # noqa: BLE001 - le service doit rester joignable
        log(f"dedup: index FAIL {exc}")
    finally:
        HASHES_READY.set()


if __name__ == "__main__":
    load_sent_dates()
    load_unnameable()
    log(f"memedl on http://{BIND}:{PORT} dir={DIR} gateway={GATEWAY} vl={VL_MODEL}")
    if not Path(GDL).exists():
        log(f"WARNING gallery-dl not found at {GDL}")
    threading.Thread(target=warm_hashes, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=renamer, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), H).serve_forever()
