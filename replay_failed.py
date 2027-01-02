#!/usr/bin/env python3
"""replay_failed — rejouer doucement les liens MemDL en échec.

Stdlib uniquement. Module + CLI, copié dans l'image à côté de memedl.py.

Sources des candidats :
  - /data/memedl.log : paires `fetch <url>` puis `FAIL ...` (échec worker),
    et `queued <url> (envoye le YYYY-MM-DD)` pour retrouver X-Sent-At.
  - optionnel : cache ntfy (`--ntfy-url`, `--ntfy-topic`, `--ntfy-token-file`),
    JSONL `event=="message"` ; les réponses du bot, alertes et commandes sont
    ignorées. Le cache ntfy est court : ce n'est pas un historique complet.

Sécurité :
  - déduplication sur `url.split("?")[0].rstrip("/")` (comme memedl.already_seen)
    et exclusion des URL déjà dans memedl-seen.txt ;
  - envoi séquentiel vers /hook, avec délai, plafonds horaire/journalier,
    arrêt après N échecs consécutifs et état persistant atomique ;
  - le jeton (fichier ou MEMEDL_TOKEN) n'est jamais affiché ;
  - les URL complètes ne sont pas journalisées par défaut (hôte + id court) ;
  - `--dry-run` n'émet aucun POST et n'écrit pas l'état ;
  - un 202/200 de /hook signifie « soumis à la file », pas « téléchargé » :
    c'est memedl-seen.txt qui fait foi à la prochaine exécution.

Config via arguments (défauts entre parenthèses) :
  --log /data/memedl.log, --seen /data/memedl-seen.txt,
  --state /data/.state/replay-state.json,
  --hook http://127.0.0.1:8765/hook,
  --token-file /secrets/memedl.token (ou env MEMEDL_TOKEN),
  --sites instagram,x, --order newest|oldest,
  --delay 180, --max-per-hour 20, --max-per-day 30,
  --max-consecutive-failures 5, --limit N,
  --dry-run, --no-state, --verbose-hosts,
  --ntfy-url, --ntfy-topic, --ntfy-token-file.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_LOG = "/data/memedl.log"
DEFAULT_SEEN = "/data/memedl-seen.txt"
DEFAULT_STATE = "/data/.state/replay-state.json"
DEFAULT_HOOK = "http://127.0.0.1:8765/hook"
DEFAULT_TOKEN_FILE = "/secrets/memedl.token"
DEFAULT_SITES = "instagram,x"
DEFAULT_DELAY = 180.0
DEFAULT_MAX_PER_HOUR = 20
DEFAULT_MAX_PER_DAY = 30
DEFAULT_MAX_CONSECUTIVE_FAILURES = 5
STATE_VERSION = 1
# Codes de sortie CLI (voir --help et README).
EXIT_CODES = {
    "done": 0,
    "limit": 0,
    "interrupted": 130,
    "consecutive_failures": 3,
    "hourly_cap": 4,
    "daily_cap": 5,
    "state_error": 6,
}

URL_RE = re.compile(r"https?://[^\s<>\"']+")
URL_TRAILING = ".,;)]}>!\"'"
SENT_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$")
LOG_QUEUED_RE = re.compile(
    r"^queued (\S+) \(envoye le (\d{4}-\d{2}-\d{2})\)")
LOG_OK_RE = re.compile(r"^OK \d+/\d+\b")

X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com",
           "mobile.twitter.com"}
TZ_PARIS = ZoneInfo("Europe/Paris")


def log(msg: str) -> None:
    """Journal horodaté sur stdout (jamais de jeton ni d'URL complète)."""
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


# ------------------------------------------------------------------ URLs / sites
def normalize_url(url: str) -> str:
    """Même normalisation que memedl.already_seen (requête et slash final)."""
    return (url or "").strip().split("?")[0].rstrip("/")


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def short_id(key: str) -> str:
    """Identifiant court et stable pour les diagnostics, sans l'URL."""
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:10]


def site_of(url: str) -> str:
    """Plateforme d'une URL : instagram, x, reddit, tiktok, youtube ou other."""
    host = host_of(url).rstrip(".")
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "instagram"
    if host in X_HOSTS or host.endswith(".x.com") or host.endswith(".twitter.com"):
        return "x"
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "reddit"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host in {"youtube.com", "www.youtube.com", "youtu.be"} or host.endswith(".youtube.com"):
        return "youtube"
    return "other"


def parse_sites(value) -> set[str]:
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    return {str(s).strip().lower() for s in raw if str(s).strip()}


def site_allowed(url: str, allowed: set[str]) -> bool:
    return "all" in allowed or site_of(url) in allowed


def load_seen(path) -> set[str]:
    """Clés déjà vues (normalisées) ; fichier absent => ensemble vide."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    keys = set()
    for line in text.splitlines():
        line = line.strip()
        if line:
            keys.add(normalize_url(line))
    return keys


# ------------------------------------------------------------------ lecture log
def _parse_log_ts(stamp: str) -> float | None:
    if not stamp:
        return None
    try:
        dt = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).timestamp()


def parse_log(text: str) -> tuple[list[tuple[str, float]], dict[str, str]]:
    """Relit memedl.log.

    Retourne (echecs, dates_envoyees) :
      - echecs : liste de (url, timestamp) pour chaque paire fetch -> FAIL ;
      - dates_envoyees : clé normalisée -> YYYY-MM-DD depuis les lignes queued.
    """
    failures: list[tuple[str, float]] = []
    sent_dates: dict[str, str] = {}
    pending: tuple[str, float | None] | None = None
    for raw in (text or "").splitlines():
        line = raw.rstrip("\r\n")
        m = LOG_LINE_RE.match(line)
        if m:
            ts = _parse_log_ts(m.group(1))
            body = m.group(2)
        else:
            ts = None
            body = line.strip()
        if body.startswith("fetch "):
            url = body[len("fetch "):].strip()
            if url:
                pending = (url, ts)
            else:
                pending = None
            continue
        if body.startswith("queued "):
            qm = LOG_QUEUED_RE.match(body)
            if qm:
                url, day = qm.group(1), qm.group(2)
                key = normalize_url(url)
                if key:
                    sent_dates.setdefault(key, day)
            continue
        if body == "FAIL" or body.startswith("FAIL "):
            if pending is not None:
                url, fetch_ts = pending
                when = ts if ts is not None else fetch_ts
                failures.append((url, when if when is not None else 0.0))
                pending = None
            continue
        if LOG_OK_RE.match(body):
            # Le worker a réussi : la paire fetch n'est pas un échec.
            pending = None
            continue
    return failures, sent_dates


# ------------------------------------------------------------------ lecture ntfy
def event_day(event: dict) -> str:
    """Jour local Europe/Paris où le message ntfy a été envoyé."""
    try:
        ts = float(event.get("time"))
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(ts) or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, TZ_PARIS).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def ntfy_event_urls(event: dict) -> list[str]:
    """URLs utiles d'un événement ntfy (comme le pont memedl-ntfy).

    Bot, alertes et commandes sont ignorés. Si `click` commence par http(s),
    il est prioritaire ; sinon toutes les URL du texte sont extraites.
    """
    if not isinstance(event, dict) or event.get("event") != "message":
        return []
    tags = event.get("tags")
    if isinstance(tags, str):
        tags = [tags]
    elif not isinstance(tags, (list, tuple)):
        tags = []
    if "memedl-bot" in tags:
        return []
    if event.get("title") == "MemeDL" and "warning" in tags:
        return []
    raw_message = event.get("message")
    text = raw_message.strip() if isinstance(raw_message, str) else ""
    if text:
        first = text.split()[0].lower()
        if first.startswith("/"):
            return []
    raw_click = event.get("click")
    click = raw_click.strip() if isinstance(raw_click, str) else ""
    if click.startswith(("http://", "https://")):
        found = [click]
    else:
        found = URL_RE.findall(text)
    return [u.rstrip(URL_TRAILING) for u in found if u.rstrip(URL_TRAILING)]


def ntfy_event_url(event: dict) -> str:
    """Compatibilité : première URL utile d'un événement ntfy."""
    urls = ntfy_event_urls(event)
    return urls[0] if urls else ""


def parse_ntfy_lines(lines) -> list[tuple[str, float, str]]:
    """Parse des lignes JSONL ntfy -> (url, timestamp, jour) par URL utile."""
    entries: list[tuple[str, float, str]] = []
    for raw in lines or []:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        line = str(raw).strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        urls = ntfy_event_urls(event)
        if not urls:
            continue
        try:
            ts = float(event.get("time") or 0.0)
            if not math.isfinite(ts) or ts < 0:
                ts = 0.0
        except (TypeError, ValueError, OverflowError):
            ts = 0.0
        day = event_day(event)
        for url in urls:
            entries.append((url, ts, day))
    return entries


def read_secret_file(path) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def fetch_ntfy(base: str, topic: str, token_file: str = "", timeout: int = 20,
               log_func=None) -> list[tuple[str, float, str]]:
    """Récupère le cache ntfy (GET poll=1&since=all). Ne casse jamais le run."""
    logger = log_func or log
    if not base or not topic:
        return []
    url = f"{base.rstrip('/')}/{topic}/json?poll=1&since=all"
    headers = {"User-Agent": "memedl-replay/1.0"}
    if token_file:
        token = read_secret_file(token_file)
        if not token:
            logger("ntfy: jeton absent ou illisible, cache ignore")
            return []
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except Exception as exc:  # noqa: BLE001 - cache optionnel
        logger(f"ntfy: cache indisponible ({type(exc).__name__})")
        return []
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return parse_ntfy_lines(str(raw).splitlines())


# ------------------------------------------------------------------ candidats
@dataclass(frozen=True)
class Candidate:
    url: str
    key: str
    site: str
    ts: float
    sent_at: str
    source: str


def candidates_from_sources(failed, sent_dates, ntfy_entries, seen=(),
                            sites=DEFAULT_SITES, order="newest") -> list[Candidate]:
    """Fusionne log + ntfy, déduplique, exclut seen et filtre les plateformes."""
    if order not in {"newest", "oldest"}:
        raise ValueError("order doit être newest ou oldest")
    if isinstance(seen, str):
        seen_iter = [seen]
    else:
        seen_iter = list(seen or [])
    seen_keys = {normalize_url(s) for s in seen_iter if str(s).strip()}
    allowed = parse_sites(sites)
    sent = {normalize_url(k): v for k, v in (sent_dates or {}).items() if v}
    records: dict[str, dict] = {}

    for url, ts in failed or []:
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        key = normalize_url(url)
        if not key:
            continue
        when = float(ts or 0.0)
        rec = records.get(key)
        sd = sent.get(key, "")
        if rec is None:
            records[key] = {"url": url, "ts": when, "sent_at": sd, "source": "log"}
        else:
            if when >= rec["ts"]:
                rec["url"] = url
                rec["ts"] = when
            if sd and not rec["sent_at"]:
                rec["sent_at"] = sd
            rec["source"] = "log"

    for url, ts, day in ntfy_entries or []:
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        key = normalize_url(url)
        if not key:
            continue
        when = float(ts or 0.0)
        rec = records.get(key)
        if rec is None:
            records[key] = {"url": url, "ts": when, "sent_at": day or "",
                            "source": "ntfy"}
        else:
            # Le timestamp du log reste prioritaire pour l'ordre.
            if rec["source"] == "ntfy" and when >= rec["ts"]:
                rec["url"] = url
                rec["ts"] = when
            if day and not rec["sent_at"]:
                rec["sent_at"] = day

    out: list[Candidate] = []
    for key, rec in records.items():
        if key in seen_keys:
            continue
        url = rec["url"]
        if not site_allowed(url, allowed):
            continue
        out.append(Candidate(url=url, key=key, site=site_of(url),
                             ts=rec["ts"], sent_at=rec.get("sent_at", ""),
                             source=rec["source"]))
    if order == "oldest":
        out.sort(key=lambda c: (c.ts, c.key))
    else:
        out.sort(key=lambda c: (-c.ts, c.key))
    return out


# ------------------------------------------------------------------ état
def iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_to_ts(value) -> float | None:
    """Inverse tolérant de iso_utc (None si absent/illisible)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def utc_hour_window(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H")


def utc_day_window(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


class ReplayState:
    """État persistant : clés rejouées, tentatives, compteurs UTC, échecs."""

    def __init__(self):
        self.replayed: set[str] = set()
        self.last_attempts: dict[str, str] = {}
        self.last_attempt_ts: float | None = None
        self.hour_window: str = ""
        self.hour_count: int = 0
        self.day_window: str = ""
        self.day_count: int = 0
        self.consecutive_failures: int = 0
        self.last_run: str = ""

    def to_dict(self) -> dict:
        return {
            "version": STATE_VERSION,
            "replayed": sorted(self.replayed),
            "last_attempts": dict(sorted(self.last_attempts.items())),
            "last_attempt_ts": self.last_attempt_ts,
            "hour_window": self.hour_window,
            "hour_count": self.hour_count,
            "day_window": self.day_window,
            "day_count": self.day_count,
            "consecutive_failures": self.consecutive_failures,
            "last_run": self.last_run,
        }

    @classmethod
    def from_dict(cls, raw) -> "ReplayState":
        st = cls()
        if not isinstance(raw, dict):
            return st
        replayed = raw.get("replayed")
        if isinstance(replayed, list):
            st.replayed = {str(x) for x in replayed if isinstance(x, str) and x}
        elif isinstance(replayed, dict):
            st.replayed = {str(k) for k, v in replayed.items() if v and isinstance(k, str)}
        attempts = raw.get("last_attempts")
        if isinstance(attempts, dict):
            st.last_attempts = {str(k): str(v) for k, v in attempts.items()
                                if isinstance(k, str) and isinstance(v, str)}
        lts = raw.get("last_attempt_ts")
        if isinstance(lts, (int, float)) and not isinstance(lts, bool):
            st.last_attempt_ts = float(lts)
        for attr in ("hour_window", "day_window", "last_run"):
            val = raw.get(attr)
            if isinstance(val, str):
                setattr(st, attr, val)
        for attr in ("hour_count", "day_count", "consecutive_failures"):
            val = raw.get(attr)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                setattr(st, attr, val)
        return st


def load_state(path) -> ReplayState:
    """Charge l'état ; absent ou corrompu => état neuf."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ReplayState()
    return ReplayState.from_dict(raw)


def save_state(path, state: ReplayState) -> None:
    """Écriture atomique (fichier temporaire dans le même dossier + replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            json.dump(state.to_dict(), fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def roll_windows(state: ReplayState, now: float) -> None:
    """Remet les compteurs à zéro quand l'heure/jour UTC change."""
    hour = utc_hour_window(now)
    if state.hour_window != hour:
        state.hour_window = hour
        state.hour_count = 0
    day = utc_day_window(now)
    if state.day_window != day:
        state.day_window = day
        state.day_count = 0


def is_already_replayed(cand: Candidate, state: ReplayState) -> bool:
    """Vrai si la clé a déjà été soumise et qu'aucun FAIL plus récent n'existe.

    Un FAIL journalisé après last_attempts[key] rouvre le candidat ; c'est
    memedl-seen.txt qui reste la référence pour un téléchargement réussi.
    """
    if cand.key not in state.replayed:
        return False
    last = iso_to_ts(state.last_attempts.get(cand.key, ""))
    if last is None:
        return True
    return cand.ts <= last


def exit_code_for(stop_reason: str) -> int:
    return EXIT_CODES.get(stop_reason, 1)


# ------------------------------------------------------------------ envoi
def read_token(token_file: str) -> str:
    """Jeton /hook : fichier d'abord, sinon MEMEDL_TOKEN. Jamais journalisé."""
    token = read_secret_file(token_file)
    if token:
        return token
    return (os.environ.get("MEMEDL_TOKEN") or "").strip()


def post_url(url: str, token: str, sent_at: str = "", hook: str = DEFAULT_HOOK,
             timeout: int = 30) -> tuple[bool, str]:
    """POST /hook -> (soumis?, détail). 2xx = soumis (pas téléchargé)."""
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "X-Token": token,
        "User-Agent": "memedl-replay/1.0",
    }
    if sent_at and SENT_AT_RE.match(sent_at):
        headers["X-Sent-At"] = sent_at
    req = urllib.request.Request(hook, data=url.encode("utf-8"), method="POST",
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                try:
                    status = resp.getcode()
                except Exception:  # noqa: BLE001
                    status = None
            body = ""
            try:
                body = resp.read(200).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                body = ""
            ok = isinstance(status, int) and 200 <= status < 300
            detail = f"{status} {body}".strip() if body else str(status)
            return ok, detail
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = (exc.read(120) or b"").decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            body = ""
        detail = f"http {exc.code}"
        if body:
            detail += f" {body}"
        return False, detail
    except Exception as exc:  # noqa: BLE001 - erreur réseau = échec
        return False, f"error {type(exc).__name__}: {str(exc)[:160]}"


def run_replay(candidates, *, state: ReplayState, state_path=None,
               delay: float = DEFAULT_DELAY,
               max_per_hour: int = DEFAULT_MAX_PER_HOUR,
               max_per_day: int = DEFAULT_MAX_PER_DAY,
               max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
               limit: int | None = None, token: str = "",
               hook: str = DEFAULT_HOOK, poster=None, clock=None, sleep=None,
               log_func=None) -> dict:
    """Rejoue les candidats un par un avec délai/plafonds/état persistant.

    `poster(url, token, sent_at) -> (bool, str)` est injectable pour les tests ;
    `clock()` et `sleep(s)` aussi (horloge factice). Si l'état ne peut pas être
    écrit avant le premier POST (ou pendant la boucle), l'envoi s'arrête.
    """
    logger = log_func or log
    clock = clock or (lambda: time.time())
    sleep = sleep or (lambda s: time.sleep(s))
    if poster is None:
        def poster(url, token, sent_at):
            return post_url(url, token, sent_at, hook=hook)
    delay = max(0.0, float(delay or 0.0))
    attempts = 0
    submitted = 0
    failed = 0
    skipped = 0
    stop_reason = "done"
    state_error = ""

    def persist():
        if state_path is not None:
            save_state(state_path, state)

    def result() -> dict:
        return {
            "submitted": submitted,
            "failed": failed,
            "skipped_replayed": skipped,
            "attempts": attempts,
            "stop_reason": stop_reason,
            "state_error": state_error,
            "state": state,
        }

    state.last_run = iso_utc(clock())
    if state_path is not None:
        # Vérifie que l'état est inscriptible AVANT tout POST : sans état
        # fiable, les plafonds et la reprise ne sont plus garantis.
        try:
            persist()
        except Exception as exc:  # noqa: BLE001 - etat non fiable => stop
            state_error = str(exc)
            stop_reason = "state_error"
            logger(f"state save FAIL: {exc}; arret avant tout envoi")
            return result()

    try:
        for cand in candidates:
            if is_already_replayed(cand, state):
                skipped += 1
                continue
            if cand.key in state.replayed:
                # Un FAIL journalisé après la dernière tentative rouvre le lien.
                state.replayed.discard(cand.key)
            if limit is not None and attempts >= limit:
                stop_reason = "limit"
                break
            if max_consecutive_failures > 0 and \
                    state.consecutive_failures >= max_consecutive_failures:
                stop_reason = "consecutive_failures"
                break
            now = clock()
            roll_windows(state, now)
            if max_per_hour >= 0 and state.hour_count >= max_per_hour:
                stop_reason = "hourly_cap"
                break
            if max_per_day >= 0 and state.day_count >= max_per_day:
                stop_reason = "daily_cap"
                break
            if delay > 0 and state.last_attempt_ts is not None:
                wait = delay - (now - state.last_attempt_ts)
                # Horloge en arrière / timestamp futur : borne à [0, delay].
                wait = max(0.0, min(delay, wait))
                if wait > 0:
                    logger(f"pause {int(math.ceil(wait))}s avant le prochain envoi")
                    sleep(wait)
                    now = clock()
                    roll_windows(state, now)
            sent_at = cand.sent_at if SENT_AT_RE.match(cand.sent_at or "") else ""
            ok, detail = poster(cand.url, token, sent_at)
            attempts += 1
            state.last_attempt_ts = now
            state.last_attempts[cand.key] = iso_utc(now)
            state.hour_count += 1
            state.day_count += 1
            label = (f"id={short_id(cand.key)} host={host_of(cand.url)} "
                     f"site={cand.site}")
            if ok:
                state.replayed.add(cand.key)
                state.consecutive_failures = 0
                submitted += 1
                logger(f"soumis {label} -> {detail}")
            else:
                state.consecutive_failures += 1
                failed += 1
                logger(f"ECHEC {label} -> {detail} "
                       f"(serie={state.consecutive_failures})")
            try:
                persist()
            except Exception as exc:  # noqa: BLE001 - etat non fiable => stop
                state_error = str(exc)
                stop_reason = "state_error"
                logger(f"state save FAIL: {exc}; arret des envois")
                break
    except KeyboardInterrupt:
        stop_reason = "interrupted"
        logger("interrompu (KeyboardInterrupt), etat sauvegarde")
    finally:
        state.last_run = iso_utc(clock())
        if state_path is not None and stop_reason != "state_error":
            try:
                persist()
            except Exception as exc:  # noqa: BLE001 - etat non fiable => stop
                state_error = str(exc)
                stop_reason = "state_error"
                logger(f"state save FAIL: {exc}")
    if max_consecutive_failures > 0 and \
            state.consecutive_failures >= max_consecutive_failures and \
            stop_reason not in ("interrupted", "state_error"):
        stop_reason = "consecutive_failures"
    return result()


# ------------------------------------------------------------------ dry-run / CLI
def dry_run_report(candidates, state: ReplayState, max_per_hour: int,
                   max_per_day: int, now: float | None = None,
                   verbose_hosts: bool = False) -> list[str]:
    """Rapport lisible sans aucune URL complète, sans mutation de l'état."""
    now = time.time() if now is None else now
    counts: dict[str, int] = {}
    hosts: dict[str, int] = {}
    for cand in candidates:
        counts[cand.site] = counts.get(cand.site, 0) + 1
        h = host_of(cand.url) or "?"
        hosts[h] = hosts.get(h, 0) + 1
    pending = [c for c in candidates if not is_already_replayed(c, state)]
    already = len(candidates) - len(pending)
    hour_used = state.hour_count if state.hour_window == utc_hour_window(now) else 0
    day_used = state.day_count if state.day_window == utc_day_window(now) else 0
    lines = [
        f"dry-run: {len(candidates)} candidat(s), {already} deja soumis, "
        f"{len(pending)} a soumettre",
        "plateformes: " + (", ".join(f"{k}={counts[k]}" for k in sorted(counts))
                           or "aucune"),
        f"heure: {hour_used}/{max_per_hour} (reste {max(0, max_per_hour - hour_used)})",
        f"jour: {day_used}/{max_per_day} (reste {max(0, max_per_day - day_used)})",
    ]
    for cand in pending[:5]:
        suffix = f" sent_at={cand.sent_at}" if cand.sent_at else ""
        lines.append(f"apercu: id={short_id(cand.key)} "
                     f"host={host_of(cand.url) or '?'} site={cand.site}{suffix}")
    if len(pending) > 5:
        lines.append(f"apercu: ... +{len(pending) - 5} autre(s)")
    if verbose_hosts:
        lines.append("hotes: " + (", ".join(f"{h}={hosts[h]}"
                                            for h in sorted(hosts)) or "aucun"))
    lines.append("dry-run: aucun POST, aucun etat ecrit")
    return lines


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="replay_failed.py",
        description="Rejoue doucement les liens MemDL en echec "
                    "(stdlib uniquement, sequentiel, reprenable).",
        epilog="Codes de sortie: 0 termine/dry-run/limite; 2 configuration ou "
               "jeton absent; 3 echecs consecutifs; 4 plafond horaire; "
               "5 plafond journalier; 6 etat non sauvegardable; "
               "130 interruption clavier.")
    p.add_argument("--log", default=DEFAULT_LOG,
                   help=f"journal memedl (defaut {DEFAULT_LOG})")
    p.add_argument("--seen", default=DEFAULT_SEEN,
                   help=f"fichier des URL deja vues (defaut {DEFAULT_SEEN})")
    p.add_argument("--state", default=DEFAULT_STATE,
                   help=f"etat persistant JSON (defaut {DEFAULT_STATE})")
    p.add_argument("--hook", default=DEFAULT_HOOK,
                   help=f"URL du hook memedl (defaut {DEFAULT_HOOK})")
    p.add_argument("--token-file", default=DEFAULT_TOKEN_FILE,
                   help="fichier du jeton /hook (defaut "
                        f"{DEFAULT_TOKEN_FILE}) ; sinon env MEMEDL_TOKEN")
    p.add_argument("--sites", default=DEFAULT_SITES,
                   help=f"plateformes autorisees, separees par des virgules "
                        f"(defaut {DEFAULT_SITES} ; 'all' pour tout)")
    p.add_argument("--order", choices=["newest", "oldest"], default="newest",
                   help="ordre par horodatage du journal (defaut newest)")
    p.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                   help=f"secondes entre deux POST (defaut {DEFAULT_DELAY:g})")
    p.add_argument("--max-per-hour", type=int, default=DEFAULT_MAX_PER_HOUR,
                   help=f"plafond par heure UTC (defaut {DEFAULT_MAX_PER_HOUR})")
    p.add_argument("--max-per-day", type=int, default=DEFAULT_MAX_PER_DAY,
                   help=f"plafond par jour UTC (defaut {DEFAULT_MAX_PER_DAY})")
    p.add_argument("--max-consecutive-failures", type=int,
                   default=DEFAULT_MAX_CONSECUTIVE_FAILURES,
                   help="arret apres N echecs consecutifs (defaut "
                        f"{DEFAULT_MAX_CONSECUTIVE_FAILURES})")
    p.add_argument("--limit", type=int, default=None,
                   help="nombre maximal de soumissions dans cette execution")
    p.add_argument("--dry-run", action="store_true",
                   help="affiche les compteurs, aucun POST, aucun etat ecrit")
    p.add_argument("--no-state", action="store_true",
                   help="ne lit ni n'ecrit le fichier d'etat")
    p.add_argument("--verbose-hosts", action="store_true",
                   help="ajoute la repartition par hote dans le dry-run")
    p.add_argument("--ntfy-url", default="",
                   help="base ntfy pour le cache optionnel (desactive si vide)")
    p.add_argument("--ntfy-topic", default="",
                   help="topic ntfy du cache optionnel")
    p.add_argument("--ntfy-token-file", default="",
                   help="fichier du jeton de lecture ntfy (optionnel)")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.delay < 0:
        parser.error("--delay doit etre >= 0")
    if args.max_per_hour < 0 or args.max_per_day < 0:
        parser.error("--max-per-hour et --max-per-day doivent etre >= 0")
    if args.max_consecutive_failures < 1:
        parser.error("--max-consecutive-failures doit etre >= 1")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit doit etre >= 0")

    try:
        log_text = Path(args.log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    failed, sent_dates = parse_log(log_text)

    ntfy_entries: list[tuple[str, float, str]] = []
    if args.ntfy_url and args.ntfy_topic:
        ntfy_entries = fetch_ntfy(args.ntfy_url, args.ntfy_topic,
                                  args.ntfy_token_file)
    elif args.ntfy_url or args.ntfy_topic:
        log("ntfy: --ntfy-url et --ntfy-topic requis ensemble, cache ignore")

    seen = load_seen(args.seen)
    candidates = candidates_from_sources(failed, sent_dates, ntfy_entries,
                                         seen, sites=args.sites,
                                         order=args.order)
    state = ReplayState() if args.no_state else load_state(args.state)

    if args.dry_run:
        for line in dry_run_report(candidates, state, args.max_per_hour,
                                   args.max_per_day,
                                   verbose_hosts=args.verbose_hosts):
            log(line)
        return 0

    actionable = [c for c in candidates if not is_already_replayed(c, state)]
    token = read_token(args.token_file)
    if not token and actionable:
        log("jeton memedl absent (--token-file ou MEMEDL_TOKEN)")
        return 2
    result = run_replay(
        candidates, state=state,
        state_path=None if args.no_state else args.state,
        delay=args.delay, max_per_hour=args.max_per_hour,
        max_per_day=args.max_per_day,
        max_consecutive_failures=args.max_consecutive_failures,
        limit=args.limit, token=token, hook=args.hook)
    log(f"fin: {result['submitted']} soumis, {result['failed']} echec(s), "
        f"{result['skipped_replayed']} deja rejoues, arret={result['stop_reason']}")
    return exit_code_for(result["stop_reason"])


if __name__ == "__main__":
    sys.exit(main())
