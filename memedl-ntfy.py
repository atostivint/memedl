#!/usr/bin/env python3
"""memedl-ntfy — un message ntfy devient un lien téléchargé OU une commande memedl.

Stdlib only, single process. Commandes reconnues sur le topic : /help /status /rename /dedup-dry /dedup.
La date d'envoi du lien (event.time, fuseau Europe/Paris) est transmise au hook
dans X-Sent-At : memedl s'en sert comme préfixe du nom de fichier.

Env:
  NT_MEMEDL_BASE            ntfy base URL           (default https://ntfy.example.invalid)
  NT_MEMEDL_TOPIC           topic to watch          (required)
  NT_MEMEDL_TOKEN_FILE      file with ntfy token    (optional, sent as Authorization: Bearer)
  NT_MEMEDL_PUBLISH_TOKEN_FILE  token with write access, for command replies (optional)
  NT_MEMEDL_HOOK            memedl hook URL         (default http://127.0.0.1:8765/hook)
  NT_MEMEDL_HOOK_TOKEN_FILE file with memedl token  (required)
  NT_MEMEDL_SINCE_FILE      resume state            (default /state/since)
  NT_MEMEDL_FIRST_LOOKBACK  where to start on cold start, ntfy since= syntax (default 10m)
"""
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = (os.environ.get("NT_MEMEDL_BASE") or "https://ntfy.example.invalid").rstrip("/")
TOPIC = (os.environ.get("NT_MEMEDL_TOPIC") or "").strip()
TOKEN_FILE = os.environ.get("NT_MEMEDL_TOKEN_FILE", "")
PUBLISH_TOKEN_FILE = os.environ.get("NT_MEMEDL_PUBLISH_TOKEN_FILE", "")
HOOK = os.environ.get("NT_MEMEDL_HOOK") or "http://127.0.0.1:8765/hook"
HOOK_TOKEN_FILE = os.environ.get("NT_MEMEDL_HOOK_TOKEN_FILE", "")
SINCE_FILE = Path(os.environ.get("NT_MEMEDL_SINCE_FILE") or "/state/since")
FIRST_LOOKBACK = os.environ.get("NT_MEMEDL_FIRST_LOOKBACK", "10m")
TZ = ZoneInfo("Europe/Paris")
URL_RE = re.compile(r"https?://[^\s<>\"']+")
COMMANDS = ("/help", "/status", "/rename", "/dedup-dry", "/dedup")
RETRIES = 0


class HookFailed(RuntimeError):
    """Le hook memedl n'a pas accepté le message : ne pas avancer `since`."""


def hook_ok(result: str) -> bool:
    """post_hook renvoie « 202 queued » / « 200 ... » en cas de succès."""
    return bool(re.match(r"^2\d\d\b", result))


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def read_secret(path: str) -> str:
    return Path(path).read_text().strip() if path else ""


def since() -> str:
    try:
        return SINCE_FILE.read_text().strip() or FIRST_LOOKBACK
    except OSError:
        return FIRST_LOOKBACK


def remember(msg_id: str) -> None:
    if not msg_id:
        return
    fd = None
    tmp = None
    try:
        SINCE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=SINCE_FILE.name + ".", suffix=".tmp", dir=SINCE_FILE.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            fh.write(msg_id + "\n")
        os.replace(tmp, SINCE_FILE)
        tmp = None
    except OSError as exc:
        log(f"state write failed: {exc}")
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


def post_hook(text: str, sent_at: str = "") -> str:
    """POST the command or URL to memedl, locally only — never publish to internet."""
    token = read_secret(HOOK_TOKEN_FILE)
    if not token:
        return "no hook token configured"
    headers = {"Content-Type": "text/plain", "X-Token": token,
               "User-Agent": "memedl-ntfy/1.0"}
    if sent_at:
        headers["X-Sent-At"] = sent_at
    req = urllib.request.Request(HOOK, data=text.encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return f"{resp.status} {resp.read().decode('utf-8', 'replace').strip()}"
    except urllib.error.HTTPError as exc:
        return f"http {exc.code} {exc.read()[:120]!r}"
    except Exception as exc:
        return f"error {exc}"


def reply(text: str) -> None:
    """Publie la réponse d'une commande sur le topic. Sans jeton d'écriture,
    la réponse reste seulement dans les logs du pod (jamais de publish à l'aveugle)."""
    token = read_secret(PUBLISH_TOKEN_FILE)
    if not token:
        log(f"reply (sans jeton d'ecriture): {text}")
        return
    req = urllib.request.Request(
        f"{BASE}/{TOPIC}", data=text.encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Title": "memes",
                 "Tags": "memedl-bot", "User-Agent": "memedl-ntfy/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            log(f"reply publiee: {resp.status}")
    except Exception as exc:
        log(f"reply FAIL: {exc}")


def event_day(event: dict) -> str:
    """Jour local (Europe/Paris) où le lien a été envoyé sur ntfy."""
    try:
        ts = event.get("time")
        if ts is None:
            return ""
        return datetime.fromtimestamp(float(ts), TZ).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def handle(event: dict) -> None:
    if event.get("event") != "message":
        return
    tags = event.get("tags")
    if isinstance(tags, str):
        tags = [tags]
    elif not isinstance(tags, (list, tuple)):
        tags = []
    if "memedl-bot" in tags:
        return
    if event.get("title") == "MemeDL" and "warning" in tags:
        return
    text = (event.get("message") or "").strip()
    log(f"msg {event.get('id', '?')} {text[:100]}")

    stripped = text.lower().split()[0] if text else ""
    if stripped in COMMANDS:
        result = post_hook(stripped)
        log(f"-> {stripped} : {result}")
        if not hook_ok(result):
            raise HookFailed(f"commande {stripped}: {result}")
        reply(f"{stripped}: {result}")
        return

    # Le pont X -> ntfy met le texte du post dans `message` et l'URL du post
    # dans `click`. Ne lire que `message` fait perdre tous les posts partagés
    # depuis le partage iOS/X. `click` est le lien canonique : on le préfère.
    click = (event.get("click") or "").strip()
    if click.startswith(("http://", "https://")):
        found = [click]
    else:
        found = URL_RE.findall(text)
    if not found:
        return
    day = event_day(event)
    for url in found:
        url = url.rstrip(".,;)]}>!\"'")
        result = post_hook(url, day)
        log(f"-> {url} : {result}")
        if not hook_ok(result):
            if result.startswith("http 400"):
                # URL refusée par memedl (validation) : inutile de bloquer le
                # flux et tous les messages suivants pour autant.
                log(f"-> {url} : refuse ({result}) - message ignore")
                continue
            # Lever ferme le flux : la boucle principale se reconnecte et
            # rejoue depuis le dernier id mémorisé, donc ce lien n'est pas perdu.
            raise HookFailed(f"hook {url}: {result}")


def stream() -> None:
    global RETRIES
    url = f"{BASE}/{TOPIC}/json?since={since()}&poll=0"
    headers = {"User-Agent": "memedl-ntfy/1.0"}
    token = read_secret(TOKEN_FILE)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=600) as resp:
        log(f"listening {BASE}/{TOPIC} since={since()}")
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            RETRIES = 0
            if event.get("event") == "open":
                log("stream open")
            handle(event)
            # Seuls les ids de messages sont des positions de reprise valides :
            # `open`/keepalive portent aussi un id, ne pas l'enregistrer.
            if event.get("event") == "message":
                remember(event.get("id", ""))


def main() -> int:
    if not TOPIC:
        log("NT_MEMEDL_TOPIC is required")
        return 2
    if not HOOK_TOKEN_FILE:
        log("NT_MEMEDL_HOOK_TOKEN_FILE is required")
        return 2
    global RETRIES
    warned = False
    while True:
        if TOKEN_FILE and not read_secret(TOKEN_FILE):
            if not warned:
                log(f"jeton ntfy absent ({TOKEN_FILE}) — en attente, rien n'est écouté")
                warned = True
            time.sleep(60)
            continue
        warned = False
        try:
            stream()
            RETRIES = 0
        except KeyboardInterrupt:
            return 0
        except Exception as exc:  # noqa: BLE001 - reconnect loop
            RETRIES += 1
            wait = min(60, 2 ** min(RETRIES, 6))
            log(f"stream lost ({exc}); retry in {wait}s")
            time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
