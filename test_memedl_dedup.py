"""Tests du dédoublonnage par SHA-256 de memedl (sans réseau ni vision)."""
import hashlib
import importlib.util
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = pathlib.Path(tempfile.mkdtemp(prefix="memedl-dedup-test-"))
os.environ["MEMEDL_DIR"] = str(ROOT / "library")
os.environ["MEMEDL_NO_VISION"] = "1"
SRC = pathlib.Path(__file__).with_name("memedl.py")
spec = importlib.util.spec_from_file_location("memedl_dedup_under_test", SRC)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.log = lambda *a, **k: None


class DedupTest(unittest.TestCase):
    def setUp(self):
        self.base = pathlib.Path(tempfile.mkdtemp(dir=ROOT))
        mod.DIR = self.base / "library"
        mod.DIR.mkdir(parents=True)
        mod.DUP_DIR = mod.DIR / "_doublons"
        mod.HASH_CACHE_FILE = self.base / ".state" / "hash-cache.json"
        mod.HASHES.clear()
        mod.HASHES_READY.clear()
        mod.STATS["dupes"] = 0

    def read_cache(self):
        return json.loads(mod.HASH_CACHE_FILE.read_text(encoding="utf-8"))

    def make_media(self, rel, data=b"meme-identique"):
        path = self.base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_copie_identique_part_dans_doublons(self):
        kept = self.make_media("library/2026-01-01/a.jpg")
        mod.load_hashes()
        incoming = self.make_media("incoming/b.jpg")
        dest = mod.place_media(incoming, "2026-01-02", "stamp-tag", 1)
        self.assertIsNone(dest)
        self.assertFalse(incoming.exists())
        self.assertEqual(len(list(mod.DUP_DIR.iterdir())), 1)
        self.assertEqual(len(mod.media_files()), 1)
        self.assertEqual(kept.read_bytes(), b"meme-identique")
        self.assertEqual(mod.STATS["dupes"], 1)

    def test_contenu_different_reste_dans_inbox(self):
        self.make_media("library/2026-01-01/a.jpg", b"un")
        mod.load_hashes()
        incoming = self.make_media("incoming/b.jpg", b"deux")
        dest = mod.place_media(incoming, "2026-01-02", "stamp-tag", 1)
        self.assertEqual(dest, mod.DIR / "2026-01-02" / "stamp-tag-01.jpg")
        self.assertTrue(dest.is_file())
        self.assertEqual(len(mod.HASHES), 2)
        self.assertEqual(mod.STATS["dupes"], 0)

    def test_collision_dans_doublons_sans_ecrasement(self):
        self.make_media("library/2026-01-01/a.jpg")
        mod.load_hashes()
        for _ in range(2):
            src = self.make_media("incoming/ meme.jpg")
            mod.place_media(src, "2026-01-02", "stamp-tag", 1)
        names = sorted(p.name for p in mod.DUP_DIR.iterdir())
        self.assertEqual(names, ["stamp-tag-01-2.jpg", "stamp-tag-01.jpg"])

    def test_dedup_existing_dry_run_puis_deplacement(self):
        self.make_media("library/2026-01-01/a.jpg", b"un")
        self.make_media("library/2026-01-02/b.jpg", b"un")
        self.make_media("library/2026-01-03/c.jpg", b"deux")
        groups, moved = mod.dedup_existing(dry_run=True)
        self.assertEqual((groups, moved), (1, 0))
        self.assertEqual(len(mod.media_files()), 3)
        groups, moved = mod.dedup_existing(dry_run=False)
        self.assertEqual((groups, moved), (1, 1))
        self.assertEqual(len(mod.media_files()), 2)
        self.assertEqual(len(list(mod.DUP_DIR.iterdir())), 1)
        self.assertEqual(len(mod.HASHES), 2)

    def test_renommage_met_a_jour_l_index(self):
        old = self.make_media("library/2026-01-01/20260101-120000-abc-01.jpg")
        mod.load_hashes()
        digest = mod.sha256_file(old)
        new = old.with_name("2026-01-01-12-00-un-meme.jpg")
        old.rename(new)
        mod.reindex_after_rename(old, new)
        self.assertEqual(mod.HASHES[digest], new)
        incoming = self.make_media("incoming/x.jpg")
        self.assertIsNone(mod.place_media(incoming, "2026-01-02", "stamp-tag", 1))

    def test_index_ignore_doublons_et_temporaires(self):
        self.make_media("library/2026-01-01/a.jpg", b"un")
        self.make_media("library/_doublons/b.jpg", b"deux")
        self.make_media("library/.tmp/c.jpg", b"trois")
        self.assertEqual(len(mod.media_files()), 1)
        self.assertEqual(mod.load_hashes(), 1)

    def test_cache_incremental_ne_relit_pas_les_fichiers_inchanges(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"un")
        b = self.make_media("library/2026-01-02/b.jpg", b"deux")
        da, db = mod.sha256_file(a), mod.sha256_file(b)
        self.assertEqual(mod.load_hashes(), 2)
        cache = self.read_cache()
        self.assertEqual(set(cache), {"2026-01-01/a.jpg", "2026-01-02/b.jpg"})
        for rel, path, digest in (("2026-01-01/a.jpg", a, da),
                                  ("2026-01-02/b.jpg", b, db)):
            st = path.stat()
            self.assertEqual(cache[rel], {"size": st.st_size,
                                          "mtime_ns": st.st_mtime_ns,
                                          "sha256": digest})
        messages = []
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha, \
                patch.object(mod, "log", messages.append):
            self.assertEqual(mod.load_hashes(), 2)
            sha.assert_not_called()
        self.assertEqual(mod.HASHES, {da: a, db: b})
        self.assertTrue(any("2 depuis cache, 0 hashes" in m for m in messages))

    def test_fichier_modifie_ou_ajoute_rehashe_seulement(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"un")
        b = self.make_media("library/2026-01-01/b.jpg", b"deux")
        mod.load_hashes()
        a.write_bytes(b"contenu-plus-long")
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            mod.load_hashes()
            self.assertEqual(sha.call_count, 1)
            self.assertEqual(sha.call_args.args[0], a)
        self.assertIn(mod.sha256_file(a), mod.HASHES)
        self.assertIn(mod.sha256_file(b), mod.HASHES)
        # mtime_ns seul change => seul b est rehaché
        st = b.stat()
        os.utime(b, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.assertNotEqual(b.stat().st_mtime_ns, st.st_mtime_ns)
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            mod.load_hashes()
            self.assertEqual(sha.call_count, 1)
            self.assertEqual(sha.call_args.args[0], b)
        # fichier ajouté => seul le nouveau est haché
        c = self.make_media("library/2026-01-03/c.jpg", b"trois")
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            mod.load_hashes()
            self.assertEqual(sha.call_count, 1)
            self.assertEqual(sha.call_args.args[0], c)
        cache = self.read_cache()
        self.assertEqual(set(cache), {"2026-01-01/a.jpg", "2026-01-01/b.jpg",
                                      "2026-01-03/c.jpg"})
        self.assertEqual(cache["2026-01-03/c.jpg"]["sha256"], mod.sha256_file(c))

    def test_fichier_supprime_purge_index_et_cache(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"un")
        b = self.make_media("library/2026-01-02/b.jpg", b"deux")
        mod.load_hashes()
        da = mod.sha256_file(a)
        b.unlink()
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 1)
            sha.assert_not_called()
        self.assertEqual(mod.HASHES, {da: a})
        self.assertEqual(set(self.read_cache()), {"2026-01-01/a.jpg"})

    def test_cache_corrompu_reconstruit_sans_exception(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"un")
        da = mod.sha256_file(a)
        mod.HASH_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        for raw in ("{pas du json", "[]", '"texte"', ""):
            mod.HASH_CACHE_FILE.write_text(raw, encoding="utf-8")
            mod.HASHES.clear()
            self.assertEqual(mod.load_hashes(), 1)
            self.assertEqual(mod.HASHES, {da: a})
            cache = self.read_cache()
            self.assertEqual(set(cache), {"2026-01-01/a.jpg"})
            self.assertEqual(cache["2026-01-01/a.jpg"]["sha256"], da)

    def test_entrees_cache_invalides_non_trustees(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"un")
        b = self.make_media("library/2026-01-01/b.jpg", b"deux")
        c = self.make_media("library/2026-01-01/c.jpg", b"trois")
        d = self.make_media("library/2026-01-01/d.jpg", b"quatre")
        sa, sb, sd = a.stat(), b.stat(), d.stat()
        raw = {
            # sha trop court
            "2026-01-01/a.jpg": {"size": sa.st_size, "mtime_ns": sa.st_mtime_ns,
                                 "sha256": "deadbeef"},
            # taille de mauvais type malgré un sha bien formé
            "2026-01-01/b.jpg": {"size": "4", "mtime_ns": sb.st_mtime_ns,
                                 "sha256": "0" * 64},
            # entrée qui n'est pas un objet
            "2026-01-01/c.jpg": "pas-un-objet",
            # sha en majuscules, non conforme
            "2026-01-01/d.jpg": {"size": sd.st_size, "mtime_ns": sd.st_mtime_ns,
                                 "sha256": "A" * 64},
        }
        mod.HASH_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        mod.HASH_CACHE_FILE.write_text(json.dumps(raw), encoding="utf-8")
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 4)
            self.assertEqual(sha.call_count, 4)
        cache = self.read_cache()
        self.assertEqual(len(cache), 4)
        for rel, path in (("2026-01-01/a.jpg", a), ("2026-01-01/b.jpg", b),
                          ("2026-01-01/c.jpg", c), ("2026-01-01/d.jpg", d)):
            digest = mod.sha256_file(path)
            self.assertEqual(cache[rel]["sha256"], digest)
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
            self.assertEqual(mod.HASHES[digest], path)

    def test_place_media_met_a_jour_le_cache(self):
        self.make_media("library/2026-01-01/a.jpg", b"un")
        mod.load_hashes()
        incoming = self.make_media("incoming/b.jpg", b"deux")
        dest = mod.place_media(incoming, "2026-01-02", "stamp-tag", 1)
        self.assertIsNotNone(dest)
        st = dest.stat()
        cache = self.read_cache()
        self.assertEqual(set(cache), {"2026-01-01/a.jpg",
                                      "2026-01-02/stamp-tag-01.jpg"})
        self.assertEqual(cache["2026-01-02/stamp-tag-01.jpg"],
                         {"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                          "sha256": mod.sha256_file(dest)})
        # doublon déplacé dans _doublons : aucune entrée dans le cache
        dup = self.make_media("incoming/c.jpg", b"un")
        self.assertIsNone(mod.place_media(dup, "2026-01-02", "stamp-tag", 1))
        self.assertEqual(set(self.read_cache()),
                         {"2026-01-01/a.jpg", "2026-01-02/stamp-tag-01.jpg"})
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 2)
            sha.assert_not_called()

    def test_reindex_apres_renommage_met_a_jour_le_cache(self):
        old = self.make_media("library/2026-01-01/20260101-120000-abc-01.jpg",
                              b"un")
        mod.load_hashes()
        digest = mod.sha256_file(old)
        new = old.with_name("2026-01-01-12-00-un-meme.jpg")
        old.rename(new)
        mod.reindex_after_rename(old, new)
        self.assertEqual(mod.HASHES[digest], new)
        rel = "2026-01-01/2026-01-01-12-00-un-meme.jpg"
        cache = self.read_cache()
        self.assertEqual(set(cache), {rel})
        st = new.stat()
        self.assertEqual(cache[rel], {"size": st.st_size,
                                      "mtime_ns": st.st_mtime_ns,
                                      "sha256": digest})
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 1)
            sha.assert_not_called()

    def test_reindex_rehashe_si_fichier_modifie_apres_index(self):
        old = self.make_media("library/2026-01-01/20260101-120000-abc-01.jpg",
                              b"ancien-contenu")
        mod.load_hashes()
        old_digest = mod.sha256_file(old)
        old.write_bytes(b"nouveau-contenu-different")
        new = old.with_name("2026-01-01-12-00-nouveau.jpg")
        old.rename(new)
        new_digest = mod.sha256_file(new)
        self.assertNotEqual(old_digest, new_digest)
        mod.reindex_after_rename(old, new)
        self.assertNotIn(old_digest, mod.HASHES)
        self.assertEqual(mod.HASHES, {new_digest: new})
        rel = "2026-01-01/2026-01-01-12-00-nouveau.jpg"
        cache = self.read_cache()
        self.assertEqual(set(cache), {rel})
        st = new.stat()
        self.assertEqual(cache[rel], {"size": st.st_size,
                                      "mtime_ns": st.st_mtime_ns,
                                      "sha256": new_digest})
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 1)
            sha.assert_not_called()
        self.assertEqual(mod.HASHES, {new_digest: new})

    def test_reindex_cache_fallback_rehashe_si_fichier_modifie(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"identique")
        b = self.make_media("library/2026-01-02/b.jpg", b"identique")
        mod.load_hashes()
        old_digest = mod.sha256_file(a)
        self.assertEqual(mod.HASHES, {old_digest: a})
        b.write_bytes(b"contenu-modifie-apres-index")
        new = b.with_name("2026-01-02-12-00-modifie.jpg")
        b.rename(new)
        new_digest = mod.sha256_file(new)
        self.assertNotEqual(old_digest, new_digest)
        mod.reindex_after_rename(b, new)
        self.assertEqual(mod.HASHES.get(old_digest), a)
        self.assertEqual(mod.HASHES.get(new_digest), new)
        rel = "2026-01-02/2026-01-02-12-00-modifie.jpg"
        cache = self.read_cache()
        self.assertEqual(set(cache), {"2026-01-01/a.jpg", rel})
        st = new.stat()
        self.assertEqual(cache[rel], {"size": st.st_size,
                                      "mtime_ns": st.st_mtime_ns,
                                      "sha256": new_digest})
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            self.assertEqual(mod.load_hashes(), 2)
            sha.assert_not_called()
        self.assertEqual(mod.HASHES.get(new_digest), new)

    def test_reindex_cache_fallback_sans_modification_reutilise_digest(self):
        a = self.make_media("library/2026-01-01/a.jpg", b"identique")
        b = self.make_media("library/2026-01-02/b.jpg", b"identique")
        mod.load_hashes()
        digest = mod.sha256_file(a)
        new = b.with_name("2026-01-02-12-00-identique.jpg")
        b.rename(new)
        with patch.object(mod, "sha256_file", wraps=mod.sha256_file) as sha:
            mod.reindex_after_rename(b, new)
            sha.assert_not_called()
        rel = "2026-01-02/2026-01-02-12-00-identique.jpg"
        self.assertEqual(self.read_cache()[rel]["sha256"], digest)
        self.assertEqual(set(self.read_cache()),
                         {"2026-01-01/a.jpg", rel})

    def test_place_media_rehashe_si_source_modifiee_apres_hash(self):
        existing = self.make_media("library/2026-01-01/a.jpg", b"existant")
        mod.load_hashes()
        existing_digest = mod.sha256_file(existing)
        src = self.make_media("incoming/b.jpg", b"initial")
        initial_digest = mod.sha256_file(src)
        new_data = b"contenu-mute-pendant-le-placement"
        expected_digest = hashlib.sha256(new_data).hexdigest()
        real_sha = mod.sha256_file
        mutated = {"done": False}

        def mutating_sha(path):
            digest = real_sha(path)
            if path == src and not mutated["done"]:
                mutated["done"] = True
                src.write_bytes(new_data)
            return digest

        with patch.object(mod, "sha256_file", side_effect=mutating_sha):
            dest = mod.place_media(src, "2026-01-02", "stamp-tag", 1)
        self.assertTrue(mutated["done"])
        self.assertIsNotNone(dest)
        self.assertEqual(dest.read_bytes(), new_data)
        self.assertEqual(mod.HASHES.get(expected_digest), dest)
        self.assertNotIn(initial_digest, mod.HASHES)
        self.assertEqual(mod.STATS["dupes"], 0)
        cache = self.read_cache()
        rel = "2026-01-02/stamp-tag-01.jpg"
        st = dest.stat()
        self.assertEqual(cache[rel], {"size": st.st_size,
                                      "mtime_ns": st.st_mtime_ns,
                                      "sha256": expected_digest})
        self.assertEqual(cache["2026-01-01/a.jpg"]["sha256"], existing_digest)

    def test_place_media_mutation_invalide_decision_doublon(self):
        kept = self.make_media("library/2026-01-01/a.jpg", b"identique")
        mod.load_hashes()
        kept_digest = mod.sha256_file(kept)
        src = self.make_media("incoming/b.jpg", b"identique")
        new_data = b"devenu-unique"
        new_digest = hashlib.sha256(new_data).hexdigest()
        real_sha = mod.sha256_file
        mutated = {"done": False}

        def mutating_sha(path):
            digest = real_sha(path)
            if path == src and not mutated["done"]:
                mutated["done"] = True
                src.write_bytes(new_data)
            return digest

        with patch.object(mod, "sha256_file", side_effect=mutating_sha):
            dest = mod.place_media(src, "2026-01-02", "stamp-tag", 1)
        self.assertTrue(mutated["done"])
        self.assertEqual(dest, mod.DIR / "2026-01-02" / "stamp-tag-01.jpg")
        self.assertEqual(dest.read_bytes(), new_data)
        self.assertFalse(mod.DUP_DIR.exists() and any(mod.DUP_DIR.iterdir()))
        self.assertEqual(mod.STATS["dupes"], 0)
        self.assertEqual(mod.HASHES[kept_digest], kept)
        self.assertEqual(mod.HASHES[new_digest], dest)
        cache = self.read_cache()
        self.assertEqual(set(cache), {"2026-01-01/a.jpg",
                                      "2026-01-02/stamp-tag-01.jpg"})
        st = dest.stat()
        self.assertEqual(cache["2026-01-02/stamp-tag-01.jpg"],
                         {"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                          "sha256": new_digest})

    def test_place_media_mutation_cree_un_doublon(self):
        kept = self.make_media("library/2026-01-01/a.jpg", b"identique")
        mod.load_hashes()
        kept_digest = mod.sha256_file(kept)
        src = self.make_media("incoming/b.jpg", b"unique-au-depart")
        initial_digest = mod.sha256_file(src)
        new_data = b"identique"
        real_sha = mod.sha256_file
        mutated = {"done": False}

        def mutating_sha(path):
            digest = real_sha(path)
            if path == src and not mutated["done"]:
                mutated["done"] = True
                src.write_bytes(new_data)
            return digest

        with patch.object(mod, "sha256_file", side_effect=mutating_sha):
            dest = mod.place_media(src, "2026-01-02", "stamp-tag", 1)
        self.assertTrue(mutated["done"])
        self.assertIsNone(dest)
        self.assertNotEqual(kept_digest, initial_digest)
        self.assertEqual(len(list(mod.DUP_DIR.iterdir())), 1)
        self.assertEqual(mod.STATS["dupes"], 1)
        self.assertEqual(mod.HASHES, {kept_digest: kept})
        self.assertEqual(set(self.read_cache()), {"2026-01-01/a.jpg"})

    def test_ecriture_atomique_sans_fichier_tmp_residuel(self):
        self.make_media("library/2026-01-01/a.jpg", b"un")
        mod.load_hashes()
        state = mod.HASH_CACHE_FILE.parent
        self.assertEqual(sorted(p.name for p in state.iterdir()),
                         ["hash-cache.json"])
        incoming = self.make_media("incoming/b.jpg", b"deux")
        mod.place_media(incoming, "2026-01-02", "stamp-tag", 1)
        self.assertEqual(sorted(p.name for p in state.iterdir()),
                         ["hash-cache.json"])
        # un échec d'écriture ne laisse pas de tmp et ne casse pas l'index
        with patch.object(mod.os, "replace", side_effect=OSError("boom")):
            self.assertEqual(mod.load_hashes(), 2)
        self.assertEqual(sorted(p.name for p in state.iterdir()),
                         ["hash-cache.json"])

    def test_healthz_et_status_exposent_hashes_ready(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), mod.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            def healthz():
                with urllib.request.urlopen(base + "/healthz", timeout=5) as r:
                    return json.load(r)

            def status():
                req = urllib.request.Request(
                    base + "/hook", data=b"/status",
                    headers={"X-Token": mod.TOKEN})
                with urllib.request.urlopen(req, timeout=5) as r:
                    return json.load(r)

            mod.HASHES_READY.clear()
            self.assertIs(healthz()["hashes_ready"], False)
            self.assertIs(status()["hashes_ready"], False)
            mod.HASHES_READY.set()
            self.assertIs(healthz()["hashes_ready"], True)
            self.assertIs(status()["hashes_ready"], True)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
