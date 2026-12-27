"""Tests du pont ntfy -> memedl : le lien X est dans `click`, pas dans `message`."""
import importlib.util
import pathlib
import tempfile
import unittest
from unittest import mock

SRC = pathlib.Path(__file__).with_name("memedl-ntfy.py")
spec = importlib.util.spec_from_file_location("memedl_ntfy", SRC)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
ORIG_REPLY = mod.reply


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        mod.log = lambda *a: None
        mod.reply = lambda *a: None
        mod.post_hook = lambda text, sent_at="": self.calls.append((text, sent_at)) or "202 queued"

    def test_post_x_avec_texte_seulement(self):
        event = {
            "event": "message",
            "id": "s8nteP8uEuCN",
            "time": 1795285565,
            "title": "X @timo_rf",
            "message": "it was a fun experiment",
            "click": "https://x.com/timo_rf/status/2123965582324502806",
        }
        mod.handle(event)
        self.assertEqual(
            self.calls,
            [("https://x.com/timo_rf/status/2123965582324502806", "2026-11-21")],
        )

    def test_lien_dans_le_texte_sans_click(self):
        mod.handle({
            "event": "message",
            "id": "plain",
            "message": "voici https://example.org/image.jpg",
        })
        self.assertEqual(self.calls, [("https://example.org/image.jpg", "")])

    def test_commande_avec_click_ne_telecharge_pas(self):
        mod.handle({
            "event": "message",
            "id": "cmd",
            "message": "/status",
            "click": "https://x.com/user/status/123",
        })
        self.assertEqual(self.calls, [("/status", "")])

    def test_seuls_les_messages_avancent_la_position(self):
        lignes = [
            b'{"id":"open1","event":"open"}',
            b'{"id":"keep1","event":"keepalive"}',
            b'{"id":"msg1","event":"message","message":"https://example.org/a.jpg"}',
        ]

        class Reponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(lignes)

        remembers = []
        mod.since = lambda: "10m"
        with mock.patch.object(mod.urllib.request, "urlopen", lambda *a, **k: Reponse()):
            with mock.patch.object(mod, "remember", remembers.append):
                mod.stream()
        self.assertEqual(remembers, ["msg1"])


    def test_echec_du_hook_ne_memorise_pas_le_message(self):
        lignes = [
            b'{"id":"open1","event":"open"}',
            b'{"id":"msg1","event":"message","message":"https://example.org/a.jpg"}',
        ]

        class Reponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(lignes)

        remembers = []
        mod.since = lambda: "10m"
        mod.post_hook = lambda *a, **k: "error <urlopen error [Errno 111] Connection refused>"
        with mock.patch.object(mod.urllib.request, "urlopen", lambda *a, **k: Reponse()):
            with mock.patch.object(mod, "remember", remembers.append):
                with self.assertRaises(mod.HookFailed):
                    mod.stream()
        self.assertEqual(remembers, [])

    def test_hook_http_403_ne_memorise_pas_non_plus(self):
        remembers = []
        mod.post_hook = lambda *a, **k: "http 403 b'forbidden'"
        mod.since = lambda: "10m"

        def lignes():
            yield b'{"id":"msg1","event":"message","message":"https://example.org/a.jpg"}'

        class Reponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(lignes())

        with mock.patch.object(mod.urllib.request, "urlopen", lambda *a, **k: Reponse()):
            with mock.patch.object(mod, "remember", remembers.append):
                with self.assertRaises(mod.HookFailed):
                    mod.stream()
        self.assertEqual(remembers, [])

    def test_hook_ok(self):
        self.assertTrue(mod.hook_ok("202 queued"))
        self.assertTrue(mod.hook_ok("200 already have it"))
        self.assertFalse(mod.hook_ok("error <urlopen error>"))
        self.assertFalse(mod.hook_ok("http 503 unavailable"))
        self.assertFalse(mod.hook_ok("no hook token configured"))

    def test_reponse_du_bot_ignoree(self):
        mod.handle({
            "event": "message",
            "id": "bot-status",
            "title": "memes",
            "tags": ["memedl-bot"],
            "message": "/status: 202 running https://example.org/status",
        })
        self.assertEqual(self.calls, [])

    def test_alerte_memedl_ignoree(self):
        mod.handle({
            "event": "message",
            "id": "alert",
            "title": "MemeDL",
            "tags": ["warning"],
            "message": "https://example.org/alerte",
        })
        self.assertEqual(self.calls, [])

    def test_tags_non_liste_ne_plante_pas(self):
        mod.handle({
            "event": "message",
            "id": "odd-tags",
            "tags": {"warning": True},
            "message": "https://example.org/a.jpg",
        })
        self.assertEqual(self.calls, [("https://example.org/a.jpg", "")])

    def test_reply_ajoute_le_tag_memedl_bot(self):
        captured = {}

        class Reponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            captured["req"] = req
            return Reponse()

        with mock.patch.object(mod, "read_secret", lambda path: "jeton"), \
                mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
            ORIG_REPLY("hello")
        req = captured["req"]
        self.assertEqual(req.get_header("Tags"), "memedl-bot")
        self.assertEqual(req.get_header("Title"), "memes")

    def test_commandes_dedup_relayees_au_hook(self):
        for command in ("/dedup-dry", "/dedup"):
            self.calls.clear()
            mod.handle({
                "event": "message",
                "id": "cmd",
                "message": command,
            })
            self.assertEqual(self.calls, [(command, "")])

    def test_reconnect_open_reinitialise_retries(self):
        lignes = [b'{"id":"open1","event":"open"}']

        class Reponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(lignes)

        mod.since = lambda: "10m"
        mod.RETRIES = 5
        with mock.patch.object(mod.urllib.request, "urlopen", lambda *a, **k: Reponse()):
            with mock.patch.object(mod, "remember", lambda *a: None):
                mod.stream()
        self.assertEqual(mod.RETRIES, 0)

    def test_remember_est_atomique_sans_fichier_tmp_orphelin(self):
        ancien = mod.SINCE_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                mod.SINCE_FILE = pathlib.Path(td) / "state" / "since"
                mod.remember("msg42")
                self.assertEqual(mod.SINCE_FILE.read_text(), "msg42\n")
                parent = mod.SINCE_FILE.parent
                self.assertEqual(list(parent.iterdir()), [mod.SINCE_FILE])

                mod.SINCE_FILE = pathlib.Path(td) / "echec" / "since"
                with mock.patch.object(mod.os, "replace", side_effect=OSError("boom")):
                    mod.remember("msg43")
                self.assertEqual(list(mod.SINCE_FILE.parent.iterdir()), [])
        finally:
            mod.SINCE_FILE = ancien

    def test_url_markdown_nettoyee(self):
        mod.handle({
            "event": "message",
            "id": "md",
            "message": "[post](https://x.com/u/status/1)",
        })
        self.assertEqual(self.calls, [("https://x.com/u/status/1", "")])

    def test_url_delimiteurs_et_query_preserves(self):
        mod.handle({
            "event": "message",
            "id": "punct",
            "message": "voir https://example.org/a/b/?x=1&y=2! et https://example.org/c}",
        })
        self.assertEqual(self.calls, [
            ("https://example.org/a/b/?x=1&y=2", ""),
            ("https://example.org/c", ""),
        ])


if __name__ == "__main__":
    unittest.main()
