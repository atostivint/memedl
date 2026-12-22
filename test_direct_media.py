#!/usr/bin/env python3
"""Test du chemin « média direct » de memedl (images de commentaire TikTok).

Lance un vrai serveur HTTP local : aucune dépendance réseau externe.
"""
import base64
import importlib.util
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parent / "memedl.py"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/origin.image"):
            body, ctype = PNG, "image/jpeg"  # TikTok sert du JPEG sous .image
        elif self.path.startswith("/picture.png"):
            body, ctype = PNG, "image/png"
        elif self.path.startswith("/empty"):
            body, ctype = b"", "image/jpeg"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory() as td:
        os.environ["MEMEDL_DIR"] = td
        spec = importlib.util.spec_from_file_location("memedl_under_test", SRC)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Une page TikTok n'est pas un média direct ; un CDN l'est.
        assert not mod.is_direct_media("https://www.tiktok.com/@user/video/123")
        assert mod.is_direct_media("https://p16-comment-sign.tiktokcdn.com/obj/x~tplv-obj.image?sig=1")
        assert mod.is_direct_media(
            "https://scontent-cdg4-2.cdninstagram.com/v/t51.2885-15/abc.jpg?stp=dst-jpg_e15")
        assert mod.is_direct_media(base + "/origin.image?x-signature=sig")
        assert mod.is_direct_media("https://example.org/picture.png")
        assert not mod.is_direct_media("https://example.org/page")

        tmp = Path(td) / ".tmp" / "test"
        tmp.mkdir(parents=True)

        res, got = mod.direct_fetch(base + "/origin.image?x-signature=sig", tmp)
        assert res is None and len(got) == 1, (res, got)
        assert got[0].name == "direct.jpg", got[0].name
        assert got[0].read_bytes() == PNG, "les octets doivent être conservés tels quels"

        for old in tmp.iterdir():
            old.unlink()
        res, got = mod.direct_fetch(base + "/picture.png", tmp)
        assert res is None and got[0].name == "direct.png", got

        for old in tmp.iterdir():
            old.unlink()
        res, got = mod.direct_fetch(base + "/empty", tmp)
        assert res.returncode != 0 and got == [], "une réponse vide doit échouer"

    server.shutdown()
    server.server_close()
    print("PASS: is_direct_media + direct_fetch (.image -> jpg, .png, vide rejeté)")


if __name__ == "__main__":
    main()
