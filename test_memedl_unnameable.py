#!/usr/bin/env python3
"""Une image sans nom exploitable ne doit pas relancer la vision toutes les 60 s.

Les dix mèmes en échec du 12/12/2026 ont produit 5 120 requêtes vision en 20 h
et gardé la BC-250 éveillée toute la nuit. Après UNNAMEABLE_LIMIT échecs, la
passe auto ignore le fichier ; un /rename manuel le rejoue.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-unnameable-test-"))
memedl = importlib.import_module("memedl")

NAME = "20261118-170444-DfxEDVMCItf-04.jpg"
OTHER = "20261208-071552-2089417016406851823-01.jpg"


class UnnameableSkipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memedl-unnameable-img-")
        self.old_dir = memedl.DIR
        self.old_file = memedl.UNNAMEABLE_FILE
        self.old_limit = memedl.UNNAMEABLE_LIMIT
        memedl.DIR = Path(self.tmp.name)
        memedl.UNNAMEABLE_FILE = memedl.DIR / ".state" / "unnameable.json"
        memedl.UNNAMEABLE_LIMIT = 3
        memedl.UNNAMEABLE.clear()
        memedl.SENT_DATES.clear()
        (memedl.DIR / NAME).write_bytes(b"x")

    def tearDown(self):
        memedl.DIR = self.old_dir
        memedl.UNNAMEABLE_FILE = self.old_file
        memedl.UNNAMEABLE_LIMIT = self.old_limit
        memedl.UNNAMEABLE.clear()
        self.tmp.cleanup()

    def _rename(self, auto=True, ocr=("", 0.0, 0), slug=""):
        with patch.object(memedl, "ocr_text", return_value=ocr), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(True, "libre")), \
             patch.object(memedl, "vision_slug", return_value=slug) as vision, \
             patch.object(memedl, "log", lambda *a: None):
            result = memedl.rename_pending(
                max_files=25, include_unnameable=not auto)
            return result, vision

    def test_trois_echecs_puis_plus_de_vision_en_passe_auto(self):
        for expected in ((0, 1), (0, 1), (0, 1)):
            result, vision = self._rename()
            self.assertEqual(result, expected)
            vision.assert_called_once()
        self.assertEqual(memedl.UNNAMEABLE[NAME], 3)
        self.assertEqual(memedl.pending_files(25), [])
        result, vision = self._rename()
        self.assertEqual(result, (0, 0))
        vision.assert_not_called()
        self.assertTrue((memedl.DIR / NAME).exists())  # nom machine conservé

    def test_etat_survit_au_redemarrage_du_pod(self):
        for _ in range(3):
            self._rename()
        self.assertTrue(memedl.UNNAMEABLE_FILE.exists())
        memedl.UNNAMEABLE.clear()
        memedl.load_unnameable()
        self.assertEqual(memedl.UNNAMEABLE[NAME], 3)
        self.assertEqual(memedl.pending_files(25), [])

    def test_rename_manuel_rejoue_et_efface_le_marqueur(self):
        for _ in range(3):
            self._rename()
        result, vision = self._rename(
            auto=False, ocr=("hello world foo bar", 90.0, 4))
        self.assertEqual(result, (1, 0))
        vision.assert_not_called()  # l'OCR suffit
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual(memedl.pending_files(25), [])
        self.assertEqual(
            len(list(memedl.DIR.glob("*-hello-world-foo-bar.jpg"))), 1)

    def test_une_nouvelle_image_reste_candidate(self):
        for _ in range(3):
            self._rename()
        (memedl.DIR / OTHER).write_bytes(b"x")
        self.assertEqual([p.name for p in memedl.pending_files(25)], [OTHER])

    def test_carte_devenue_indisponible_ne_consume_pas_un_essai(self):
        (memedl.DIR / OTHER).write_bytes(b"x")
        with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", side_effect=[
                 (True, "libre"), (False, "requete-en-cours")]), \
             patch.object(memedl, "vision_slug", return_value="un-nom") as vision, \
             patch.object(memedl, "log", lambda *a: None):
            done, failed = memedl.rename_pending(max_files=2)
        self.assertEqual((done, failed), (1, 1))  # 1 renommee, 1 reportee
        self.assertEqual(vision.call_count, 1)
        self.assertEqual(memedl.UNNAMEABLE, {})  # la 2e n'a pas brûlé d'essai
        self.assertEqual([p.name for p in memedl.pending_files(25)], [OTHER])

    def test_modele_absent_ne_consume_pas_d_essai(self):
        for _ in range(5):
            with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
                 patch.object(memedl, "vision_available", return_value=False), \
                 patch.object(memedl, "vision_slug") as vision, \
                 patch.object(memedl, "log", lambda *a: None):
                self.assertEqual(memedl.rename_pending(max_files=25), (0, 1))
                vision.assert_not_called()
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual([p.name for p in memedl.pending_files(25)], [NAME])

    def test_no_vision_configure_compte_toujours_les_echecs(self):
        with patch.object(memedl, "NO_VISION", True):
            for _ in range(3):
                with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
                     patch.object(memedl, "vision_available", return_value=False), \
                     patch.object(memedl, "log", lambda *a: None):
                    self.assertEqual(memedl.rename_pending(max_files=25), (0, 1))
        self.assertEqual(memedl.UNNAMEABLE[NAME], 3)
        self.assertEqual(memedl.pending_files(25), [])

    def test_image_abandonnee_declenche_une_alerte(self):
        with patch.object(memedl, "send_alert") as alert:
            for _ in range(3):
                self._rename()
        self.assertEqual(alert.call_count, 3)
        self.assertIn("impossible(s) a nommer", alert.call_args.args[0])
        self.assertTrue(alert.call_args.kwargs.get("force"))


if __name__ == "__main__":
    unittest.main()
