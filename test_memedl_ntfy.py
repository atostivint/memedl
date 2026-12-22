"""Tests du pont ntfy -> memedl : le lien X est dans `click`, pas dans `message`."""
import importlib.util
import pathlib
import unittest
from unittest import mock

SRC = pathlib.Path(__file__).with_name("memedl-ntfy.py")
spec = importlib.util.spec_from_file_location("memedl_ntfy", SRC)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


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


if __name__ == "__main__":
    unittest.main()
