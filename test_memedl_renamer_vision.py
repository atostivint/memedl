#!/usr/bin/env python3
"""Vision configuree mais modele absent : ne pas boucler en echecs/alertes.

Quand NO_VISION est desactive mais que le modele VL n'est pas servi par la
passerelle, la passe auto reporte tout le lot (ni OCR, ni renommage, ni
STATS["rename_failed"], ni alerte). Un /rename manuel essaie quand meme
l'OCR : les images nommees par OCR sont renommees, les autres sont reportees
sans compter comme echecs ni bruler un essai UNNAMEABLE.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-renamer-vision-test-"))
memedl = importlib.import_module("memedl")

OCR_IMG = "20261208-120000-abcdef.jpg"
NOVISION_IMG = "20261208-120001-ghijkl.jpg"
OCR_OK = ("hello world foo bar", 90.0, 4)
OCR_EMPTY = ("", 0.0, 0)


class RenamerVisionAbsentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memedl-rename-vision-")
        self.old_dir = memedl.DIR
        self.old_unnameable_file = memedl.UNNAMEABLE_FILE
        self.old_sent_file = memedl.SENT_FILE
        self.old_limit = memedl.UNNAMEABLE_LIMIT
        self.old_defer_logged = memedl._VISION_DEFER_LOGGED
        memedl.DIR = Path(self.tmp.name)
        memedl.UNNAMEABLE_FILE = memedl.DIR / ".state" / "unnameable.json"
        memedl.SENT_FILE = memedl.DIR / ".state" / "sent-dates.json"
        memedl.UNNAMEABLE_LIMIT = 3
        memedl.UNNAMEABLE.clear()
        memedl.SENT_DATES.clear()
        memedl._VISION_DEFER_LOGGED = False
        self.stats_before = dict(memedl.STATS)

    def tearDown(self):
        memedl.DIR = self.old_dir
        memedl.UNNAMEABLE_FILE = self.old_unnameable_file
        memedl.SENT_FILE = self.old_sent_file
        memedl.UNNAMEABLE_LIMIT = self.old_limit
        memedl._VISION_DEFER_LOGGED = self.old_defer_logged
        memedl.UNNAMEABLE.clear()
        memedl.SENT_DATES.clear()
        memedl.STATS.clear()
        memedl.STATS.update(self.stats_before)
        self.tmp.cleanup()

    def test_passe_auto_reportee_sans_ocr_renom_echec_ni_alerte(self):
        (memedl.DIR / OCR_IMG).write_bytes(b"x")
        logs = []
        with patch.object(memedl, "NO_VISION", False), \
             patch.object(memedl, "vision_available", return_value=False), \
             patch.object(memedl, "ocr_text") as ocr, \
             patch.object(memedl, "vision_slug") as vision, \
             patch.object(memedl, "card_state") as card, \
             patch.object(memedl, "rename_pending") as rename, \
             patch.object(memedl, "send_alert") as alert, \
             patch.object(memedl, "log", logs.append):
            memedl.rename_if_free()
            memedl.rename_if_free()
        ocr.assert_not_called()
        vision.assert_not_called()
        card.assert_not_called()
        rename.assert_not_called()
        alert.assert_not_called()
        self.assertTrue((memedl.DIR / OCR_IMG).exists())
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual(memedl.STATS["rename_failed"],
                         self.stats_before["rename_failed"])
        self.assertEqual(memedl.STATS["renamed"],
                         self.stats_before["renamed"])
        defer_logs = [m for m in logs if "passe reportee" in m and "vision" in m]
        self.assertEqual(len(defer_logs), 1)

    def test_passe_auto_no_vision_ne_verifie_pas_le_modele_vision(self):
        (memedl.DIR / OCR_IMG).write_bytes(b"x")
        with patch.object(memedl, "NO_VISION", True), \
             patch.object(memedl, "vision_available") as vision_avail, \
             patch.object(memedl, "card_state", return_value=(True, "libre")), \
             patch.object(memedl, "rename_pending") as rename, \
             patch.object(memedl, "log", lambda *a: None):
            memedl.rename_if_free()
        vision_avail.assert_not_called()
        rename.assert_called_once_with(max_files=memedl.RENAME_BATCH)

    def test_rename_manuel_vision_absente_renomme_ocr_et_reportee(self):
        (memedl.DIR / OCR_IMG).write_bytes(b"x")
        (memedl.DIR / NOVISION_IMG).write_bytes(b"x")
        logs = []
        with patch.object(memedl, "NO_VISION", False), \
             patch.object(memedl, "vision_available", return_value=False), \
             patch.object(memedl, "ocr_text",
                          side_effect=[OCR_OK, OCR_EMPTY]) as ocr, \
             patch.object(memedl, "vision_slug") as vision, \
             patch.object(memedl, "card_state") as card, \
             patch.object(memedl, "send_alert") as alert, \
             patch.object(memedl, "log", logs.append):
            done, failed = memedl.rename_pending(max_files=25)
        self.assertEqual((done, failed), (1, 0))
        self.assertEqual(ocr.call_count, 2)
        vision.assert_not_called()
        card.assert_not_called()
        alert.assert_not_called()
        self.assertFalse((memedl.DIR / OCR_IMG).exists())
        self.assertEqual(len(list(memedl.DIR.glob("*-hello-world-foo-bar.jpg"))), 1)
        self.assertTrue((memedl.DIR / NOVISION_IMG).exists())
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual(memedl.STATS["rename_failed"],
                         self.stats_before["rename_failed"])
        self.assertEqual(memedl.STATS["unnameable"], 0)
        self.assertEqual(memedl.STATS["renamed"],
                         self.stats_before["renamed"] + 1)
        self.assertTrue(any("rename REPORTE " + NOVISION_IMG in m for m in logs))
        # La passe suivante reporte encore l'image sans nom, sans echec.
        with patch.object(memedl, "NO_VISION", False), \
             patch.object(memedl, "vision_available", return_value=False), \
             patch.object(memedl, "ocr_text", return_value=OCR_EMPTY), \
             patch.object(memedl, "vision_slug") as vision, \
             patch.object(memedl, "send_alert") as alert, \
             patch.object(memedl, "log", lambda *a: None):
            done2, failed2 = memedl.rename_pending(max_files=25)
        self.assertEqual((done2, failed2), (0, 0))
        vision.assert_not_called()
        alert.assert_not_called()
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual(memedl.STATS["rename_failed"],
                         self.stats_before["rename_failed"])

    def test_no_vision_configure_compte_toujours_echecs_et_alertes(self):
        (memedl.DIR / NOVISION_IMG).write_bytes(b"x")
        with patch.object(memedl, "NO_VISION", True), \
             patch.object(memedl, "vision_available", return_value=False), \
             patch.object(memedl, "ocr_text", return_value=OCR_EMPTY), \
             patch.object(memedl, "vision_slug") as vision, \
             patch.object(memedl, "send_alert") as alert, \
             patch.object(memedl, "log", lambda *a: None):
            results = [memedl.rename_pending(max_files=25) for _ in range(3)]
        vision.assert_not_called()
        self.assertEqual(results, [(0, 1), (0, 1), (0, 1)])
        self.assertEqual(memedl.UNNAMEABLE[NOVISION_IMG], 3)
        self.assertEqual(memedl.pending_files(25), [])
        self.assertEqual(memedl.STATS["rename_failed"],
                         self.stats_before["rename_failed"] + 3)
        self.assertEqual(alert.call_count, 3)
        self.assertIn("renommage en echec", alert.call_args_list[0].args[0])
        self.assertIn("impossible(s) a nommer", alert.call_args_list[2].args[0])
        self.assertTrue(alert.call_args_list[2].kwargs.get("force"))

    def test_vision_disponible_renomme_par_ocr_ou_vision(self):
        (memedl.DIR / OCR_IMG).write_bytes(b"x")
        (memedl.DIR / NOVISION_IMG).write_bytes(b"x")
        with patch.object(memedl, "NO_VISION", False), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(True, "libre")), \
             patch.object(memedl, "ocr_text",
                          side_effect=[OCR_OK, OCR_EMPTY]), \
             patch.object(memedl, "vision_slug",
                          return_value="un-super-meme") as vision, \
             patch.object(memedl, "send_alert") as alert, \
             patch.object(memedl, "log", lambda *a: None):
            done, failed = memedl.rename_pending(max_files=25)
        self.assertEqual((done, failed), (2, 0))
        vision.assert_called_once()
        alert.assert_not_called()
        self.assertEqual(len(list(memedl.DIR.glob("*-hello-world-foo-bar.jpg"))), 1)
        self.assertEqual(len(list(memedl.DIR.glob("*-super-meme.jpg"))), 1)
        self.assertEqual(memedl.UNNAMEABLE, {})
        self.assertEqual(memedl.STATS["rename_failed"],
                         self.stats_before["rename_failed"])
        self.assertEqual(memedl.STATS["renamed"],
                         self.stats_before["renamed"] + 2)


if __name__ == "__main__":
    unittest.main()
