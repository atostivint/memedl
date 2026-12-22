#!/usr/bin/env python3
"""Tests du backoff memedl après un échec 5xx de vision_slug (tâche D5).

Quand llama-swap répond HTTP 500 (upstream exited prematurely), chaque 500
remet à zéro le compteur d'inactivité de la BC-250 : la passe auto doit alors
espacer ses itérations 300 -> 900 -> 3600 s (plafond 3600) au lieu de
RENAME_POLL, jusqu'à ce qu'une passe se déroule sans aucun 5xx. Les erreurs
non-5xx ne déclenchent jamais le backoff.
"""

import importlib
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-backoff-test-"))
memedl = importlib.import_module("memedl")


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "http://bc250-gateway:8100/v1/chat/completions",
        code, f"HTTP Error {code}", {}, io.BytesIO(b""))


def offpeak_503() -> urllib.error.HTTPError:
    body = (b'{"error":{"message":"low-priority deferred (outside_off_peak)",'
            b'"type":"off_peak_deferred","retry_after_s":31838}}')
    return urllib.error.HTTPError(
        "http://bc250-gateway:8100/v1/chat/completions",
        503, "Service Unavailable", {}, io.BytesIO(body))


class BackoffDelayTest(unittest.TestCase):
    """Paliers de backoff_delay / note_vision_5xx / note_pass_clean."""

    def setUp(self):
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0

    def tearDown(self):
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0

    def test_delai_normal_sans_echec(self):
        self.assertEqual(memedl.backoff_delay(), memedl.RENAME_POLL)
        self.assertEqual(memedl.STATS["vision_backoff_s"], 0)

    def test_sequence_300_900_3600_puis_plafond_3600(self):
        got = [memedl.note_vision_5xx() for _ in range(5)]
        self.assertEqual(got, [300, 900, 3600, 3600, 3600])
        self.assertEqual(memedl.backoff_delay(), 3600)
        self.assertEqual(memedl.STATS["vision_5xx"], 5)
        self.assertEqual(memedl.STATS["vision_backoff_s"], 3600)

    def test_reset_apres_passe_sans_5xx(self):
        memedl.note_vision_5xx()
        memedl.note_vision_5xx()
        self.assertEqual(memedl.backoff_delay(), 900)
        memedl.note_pass_clean()
        self.assertEqual(memedl.STATS["vision_5xx"], 0)
        self.assertEqual(memedl.STATS["vision_backoff_s"], 0)
        self.assertEqual(memedl.backoff_delay(), memedl.RENAME_POLL)


class RenamerPassTest(unittest.TestCase):
    """La boucle renamer dort RENAME_POLL, puis backoff, et se réinitialise."""

    def setUp(self):
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0
        self.sleeps = []
        patcher = patch.object(memedl.time, "sleep", self.sleeps.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0

    def test_passe_sans_5xx_dort_rename_poll(self):
        with patch.object(memedl, "rename_if_free") as rif:
            delay = memedl.renamer_pass()
        self.assertEqual(delay, memedl.RENAME_POLL)
        self.assertEqual(self.sleeps, [memedl.RENAME_POLL])
        rif.assert_called_once()
        self.assertEqual(memedl.STATS["vision_5xx"], 0)

    def test_5xx_consecutifs_puis_plafond(self):
        def passe_qui_5xx():
            memedl.note_vision_5xx()  # vision_slug a répondu 500 pendant la passe

        with patch.object(memedl, "rename_if_free", side_effect=passe_qui_5xx):
            delays = [memedl.renamer_pass() for _ in range(5)]
        self.assertEqual(delays, [memedl.RENAME_POLL, 300, 900, 3600, 3600])
        self.assertEqual(self.sleeps, delays)
        self.assertEqual(memedl.STATS["vision_5xx"], 5)

    def test_reset_du_backoff_apres_une_passe_sans_5xx(self):
        def passe_qui_5xx():
            memedl.note_vision_5xx()

        with patch.object(memedl, "rename_if_free", side_effect=passe_qui_5xx):
            memedl.renamer_pass()
            memedl.renamer_pass()
        self.assertEqual(memedl.STATS["vision_5xx"], 2)
        # Passe suivante : dort encore 900 s (backoff actif), puis reset.
        with patch.object(memedl, "rename_if_free"):
            delay = memedl.renamer_pass()
        self.assertEqual(delay, 900)
        self.assertEqual(memedl.STATS["vision_5xx"], 0)
        self.assertEqual(memedl.STATS["vision_backoff_s"], 0)
        # Passe d'après : retour à RENAME_POLL.
        with patch.object(memedl, "rename_if_free"):
            self.assertEqual(memedl.renamer_pass(), memedl.RENAME_POLL)

    def test_carte_occupee_sans_vision_compte_comme_passe_propre(self):
        memedl.note_vision_5xx()
        self.assertEqual(memedl.backoff_delay(), 300)
        with patch.object(memedl, "rename_if_free") as rif:
            rif.side_effect = None  # carte occupée : rename_if_free returns early
            delay = memedl.renamer_pass()
        self.assertEqual(delay, 300)  # a dormi 300 s cette fois
        self.assertEqual(memedl.STATS["vision_5xx"], 0)  # aucun 5xx -> reset
        with patch.object(memedl, "rename_if_free"):
            self.assertEqual(memedl.renamer_pass(), memedl.RENAME_POLL)


class Vision5xxDetectionTest(unittest.TestCase):
    """rename_pending ne déclenche le backoff que sur un HTTPError >= 500."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memedl-backoff-img-")
        self.old_dir = memedl.DIR
        memedl.DIR = Path(self.tmp.name)
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0
        (memedl.DIR / "20261208-120000-abcdef.jpg").write_bytes(b"x")

    def tearDown(self):
        memedl.DIR = self.old_dir
        memedl.STATS["vision_5xx"] = 0
        memedl.STATS["vision_backoff_s"] = 0
        self.tmp.cleanup()

    def _rename(self, side_effect):
        with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(True, "libre")), \
             patch.object(memedl, "vision_slug", side_effect=side_effect), \
             patch.object(memedl, "log", lambda *a: None):
            return memedl.rename_pending(max_files=1)

    def test_http_500_de_vision_slug_declenche_le_backoff(self):
        done, failed = self._rename(http_error(500))
        self.assertEqual((done, failed), (0, 1))
        self.assertEqual(memedl.STATS["vision_5xx"], 1)
        self.assertEqual(memedl.backoff_delay(), 300)
        self.assertEqual(memedl.STATS["vision_backoff_s"], 300)

    def test_5xx_consecutifs_dans_rename_pending_cumulent_jusquau_plafond(self):
        for code in (500, 502, 503):
            self._rename(http_error(code))
        self.assertEqual(memedl.STATS["vision_5xx"], 3)
        self.assertEqual(memedl.backoff_delay(), 3600)
        self._rename(http_error(500))
        self.assertEqual(memedl.backoff_delay(), 3600)  # plafond

    def test_http_4xx_ne_declenche_pas_le_backoff(self):
        done, failed = self._rename(http_error(404))
        self.assertEqual((done, failed), (0, 1))
        self.assertEqual(memedl.STATS["vision_5xx"], 0)
        self.assertEqual(memedl.backoff_delay(), memedl.RENAME_POLL)

    def test_erreur_reseau_non_http_ne_declenche_pas_le_backoff(self):
        done, failed = self._rename(urllib.error.URLError("connection refused"))
        self.assertEqual((done, failed), (0, 1))
        self.assertEqual(memedl.STATS["vision_5xx"], 0)
        self.assertEqual(memedl.backoff_delay(), memedl.RENAME_POLL)

    def test_succes_rename_ne_declenche_pas_le_backoff(self):
        with patch.object(memedl, "ocr_text", return_value=("hello world foo bar", 90.0, 4)), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "vision_slug") as slug, \
             patch.object(memedl, "log", lambda *a: None):
            done, failed = memedl.rename_pending(max_files=1)
        self.assertEqual((done, failed), (1, 0))
        slug.assert_not_called()  # OCR suffisant, pas de vision
        self.assertEqual(memedl.STATS["vision_5xx"], 0)
        self.assertEqual(memedl.backoff_delay(), memedl.RENAME_POLL)

    def test_503_offpeak_ne_compte_pas_comme_un_echec(self):
        with patch.object(memedl, "send_alert") as alert:
            done, failed = self._rename(offpeak_503())
        self.assertEqual((done, failed), (0, 0))
        self.assertEqual(memedl.STATS["vision_5xx"], 1)
        self.assertEqual(memedl.backoff_delay(), 300)
        self.assertEqual(memedl.UNNAMEABLE, {})
        alert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
