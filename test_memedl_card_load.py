#!/usr/bin/env python3
"""Tests du garde-fou de charge BC-250 pour le renommage memedl."""
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-card-test-"))
os.environ.setdefault("MEMEDL_NO_VISION", "1")
memedl = importlib.import_module("memedl")


def fake_gateway(active=0, state="ready", loaded=(), fail=False):
    def urlopen(url, *args, **kwargs):
        if fail:
            raise OSError("gateway down")
        url = getattr(url, "full_url", str(url))
        if url.endswith("/admin/status"):
            payload = {"state": state, "active_requests": active,
                       "idle_for_s": 12.0, "idle_timeout_s": 900.0}
        elif url.endswith("/v1/models"):
            ids = list(loaded) + ["modele-inactif"]
            payload = {"data": [
                {"id": mid, "status": {"value": "loaded" if mid in loaded else "unloaded"}}
                for mid in ids
            ]}
        else:
            raise AssertionError(f"URL inattendue: {url}")
        return io.BytesIO(json.dumps(payload).encode())
    return urlopen


class CardStateTest(unittest.TestCase):
    def test_une_requete_en_cours_rend_la_carte_indisponible(self):
        with patch.object(memedl.urllib.request, "urlopen",
                          side_effect=fake_gateway(active=2)):
            self.assertEqual(memedl.card_state(), (False, "requete-en-cours"))

    def test_un_autre_modele_resident_rend_la_carte_indisponible(self):
        with patch.object(memedl.urllib.request, "urlopen",
                          side_effect=fake_gateway(loaded=["Inkling-2-Mini-UD-IQ2_XXS"])):
            self.assertEqual(memedl.card_state(), (False, "modele-occupe"))

    def test_un_demarrage_en_cours_rend_la_carte_indisponible(self):
        with patch.object(memedl.urllib.request, "urlopen",
                          side_effect=fake_gateway(state="waking")):
            self.assertEqual(memedl.card_state(), (False, "demarrage-en-cours"))

    def test_passerelle_indisponible_est_un_echec_ferme(self):
        with patch.object(memedl.urllib.request, "urlopen",
                          side_effect=fake_gateway(fail=True)):
            self.assertEqual(memedl.card_state(), (False, "gateway-indisponible"))

    def test_gw_req_ajoute_bearer_seulement_si_cle_definie(self):
        with patch.object(memedl, "GATEWAY_API_KEY", "bc250_test_token"):
            req = memedl._gw_req("http://bc250-gateway:8100/v1/models")
            self.assertEqual(req.get_header("Authorization"), "Bearer bc250_test_token")
        with patch.object(memedl, "GATEWAY_API_KEY", ""):
            req = memedl._gw_req("http://bc250-gateway:8100/v1/models")
            self.assertIsNone(req.get_header("Authorization"))


class AutoPassTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memedl-passe-")
        self.old_dir = memedl.DIR
        memedl.DIR = Path(self.tmp.name)

    def tearDown(self):
        memedl.DIR = self.old_dir
        self.tmp.cleanup()

    def test_passe_auto_reportee_si_carte_occupee(self):
        (memedl.DIR / "20261129-120000-abcdef.jpg").write_bytes(b"x")
        with patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(False, "modele-occupe")), \
             patch.object(memedl, "rename_pending") as rename:
            memedl.rename_if_free()
            rename.assert_not_called()

    def test_passe_auto_prend_le_lot_maximal_si_carte_libre(self):
        (memedl.DIR / "20261129-120000-abcdef.jpg").write_bytes(b"x")
        with patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(True, "libre")), \
             patch.object(memedl, "rename_pending") as rename:
            memedl.rename_if_free()
            rename.assert_called_once_with(max_files=memedl.RENAME_BATCH)
        self.assertEqual(memedl.RENAME_BATCH, 25)

    def test_sans_image_en_attente_pas_de_requete_vers_la_passerelle(self):
        card = MagicMock()
        with patch.object(memedl, "card_state", card), \
             patch.object(memedl, "rename_pending") as rename:
            memedl.rename_if_free()
            card.assert_not_called()
            rename.assert_not_called()

    def test_les_doublons_ranges_ne_sont_pas_des_candidats(self):
        dupes = memedl.DIR / "_doublons"
        dupes.mkdir()
        (dupes / "20261129-120000-doublon.jpg").write_bytes(b"x")
        self.assertEqual(memedl.pending_files(10), [])

    def test_vision_est_desactivee_si_la_carte_est_occupee(self):
        (memedl.DIR / "20261129-120000-abcdef.jpg").write_bytes(b"x")
        slug = MagicMock(return_value="un-nom")
        with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", return_value=(False, "modele-occupe")), \
             patch.object(memedl, "vision_slug", slug):
            done, failed = memedl.rename_pending(max_files=1)
        self.assertEqual((done, failed), (0, 1))
        slug.assert_not_called()

    def test_vision_s_arrete_si_la_carte_se_charge_en_cours_de_passe(self):
        (memedl.DIR / "20261129-120000-aaa.jpg").write_bytes(b"x")
        (memedl.DIR / "20261129-120001-bbb.jpg").write_bytes(b"x")
        slug = MagicMock(return_value="un-nom")
        with patch.object(memedl, "ocr_text", return_value=("", 0.0, 0)), \
             patch.object(memedl, "vision_available", return_value=True), \
             patch.object(memedl, "card_state", side_effect=[
                 (True, "libre"), (False, "requete-en-cours")]), \
             patch.object(memedl, "vision_slug", slug):
            memedl.rename_pending(max_files=2)
        self.assertEqual(slug.call_count, 1)


if __name__ == "__main__":
    unittest.main()
