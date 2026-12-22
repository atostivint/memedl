"""Tests du dédoublonnage par SHA-256 de memedl (sans réseau ni vision)."""
import importlib.util
import os
import pathlib
import tempfile
import unittest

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
        mod.HASHES.clear()
        mod.STATS["dupes"] = 0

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


if __name__ == "__main__":
    unittest.main()
