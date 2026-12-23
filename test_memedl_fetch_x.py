#!/usr/bin/env python3
"""fetch_x : un tweet porte une image, une vidéo, ou une galerie mixte.

yt-dlp ne rend que les vidéos/GIF (son extracteur Twitter ignore les photos) ;
gallery-dl avec `extractor.twitter.videos=false` ne rend que les photos. Les
deux passent toujours et les fichiers sont fusionnés.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-fetchx-test-"))
memedl = importlib.import_module("memedl")

TWEET = "https://x.com/compte/status/123456789"


class FakeCompleted:
    def __init__(self, rc=0, stderr=""):
        self.returncode = rc
        self.stderr = stderr


class FetchXTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="memedl-fetchx-")
        self.tmp = Path(self.tmpdir.name)
        patcher = patch.object(memedl, "log", lambda *a: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmpdir.cleanup)

    def _fake_run(self, ytdlp_files=(), gallery_files=(), ytdlp_rc=0,
                  ytdlp_err="", gallery_rc=0, gallery_err=""):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == memedl.YTDLP:
                for name in ytdlp_files:
                    (self.tmp / name).write_bytes(b"video")
                return FakeCompleted(ytdlp_rc, ytdlp_err)
            if cmd[0] == memedl.GDL:
                dest = Path(cmd[cmd.index("--directory") + 1])
                dest.mkdir(parents=True, exist_ok=True)
                for name in gallery_files:
                    (dest / name).write_bytes(b"photo")
                return FakeCompleted(gallery_rc, gallery_err)
            raise AssertionError(f"commande inattendue: {cmd}")

        return calls, run

    def _capture_logs(self):
        lines = []
        patcher = patch.object(memedl, "log", lines.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        return lines

    def test_galerie_mixte_fusionne_video_et_photos(self):
        calls, run = self._fake_run(ytdlp_files=["x.mp4"],
                                    gallery_files=["p1.jpg", "p2.jpg"])
        with patch.object(memedl.subprocess, "run", run), \
             patch.object(memedl, "has_audio", return_value=True):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual(sorted(p.name for p in got), ["p1.jpg", "p2.jpg", "x.mp4"])
        self.assertEqual(len(calls), 2)
        gdl_cmd = [c for c in calls if c[0] == memedl.GDL][0]
        self.assertIn("extractor.twitter.videos=false", gdl_cmd)

    def test_video_seule_garde_la_video(self):
        calls, run = self._fake_run(ytdlp_files=["x.mp4"])
        with patch.object(memedl.subprocess, "run", run), \
             patch.object(memedl, "has_audio", return_value=True):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual([p.name for p in got], ["x.mp4"])
        self.assertIn("extractor.twitter.videos=false", calls[1])

    def test_photo_seule_quand_ytdlp_ne_trouve_pas_de_video(self):
        _, run = self._fake_run(ytdlp_rc=1,
                                ytdlp_err="ERROR: [twitter] 123: No video could be found in this tweet",
                                gallery_files=["p1.jpg", "p2.jpg"])
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual(sorted(p.name for p in got), ["p1.jpg", "p2.jpg"])

    def test_video_muette_convertie_en_gif(self):
        gif = self.tmp / "x.gif"

        def fake_convert(path):
            gif.write_bytes(b"gif")
            path.unlink()
            return gif

        _, run = self._fake_run(ytdlp_files=["x.mp4"], gallery_files=["p1.jpg"])
        with patch.object(memedl.subprocess, "run", run), \
             patch.object(memedl, "has_audio", return_value=False), \
             patch.object(memedl, "convert_to_gif", side_effect=fake_convert):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual(sorted(p.name for p in got), ["p1.jpg", "x.gif"])

    def test_echec_des_deux_rend_l_erreur(self):
        _, run = self._fake_run(ytdlp_rc=1, ytdlp_err="No video could be found in this tweet",
                                gallery_rc=1)
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertEqual(got, [])
        self.assertIsNotNone(res)
        self.assertNotEqual(res.returncode, 0)

    def test_gallery_fetch_sans_option_x_pour_un_autre_site(self):
        calls, run = self._fake_run(gallery_files=["p1.jpg"])
        url = "https://www.reddit.com/r/comments/abc/"
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.gallery_fetch(url, self.tmp, photos_only=True)
        self.assertEqual(res.returncode, 0)
        self.assertEqual([p.name for p in got], ["p1.jpg"])
        self.assertNotIn("extractor.twitter.videos=false", calls[0])

    def test_tweet_sans_video_n_ecrit_pas_de_ligne_fail(self):
        lines = self._capture_logs()
        _, run = self._fake_run(
            ytdlp_rc=1,
            ytdlp_err="ERROR: [twitter] 123: No video could be found in this tweet",
            gallery_files=["p1.jpg", "p2.jpg"])
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual(sorted(p.name for p in got), ["p1.jpg", "p2.jpg"])
        self.assertFalse([l for l in lines if "FAIL" in l or "No video" in l])

    def test_media_non_video_n_ecrit_pas_de_ligne_fail(self):
        lines = self._capture_logs()
        _, run = self._fake_run(
            ytdlp_rc=1,
            ytdlp_err="ERROR: [twitter] 123: Media #1 is not a video",
            gallery_files=["p1.jpg"])
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertIsNone(res)
        self.assertEqual([p.name for p in got], ["p1.jpg"])
        self.assertFalse([l for l in lines if "FAIL" in l])

    def test_sans_video_et_gallery_en_echec_remonte_l_erreur_gallery(self):
        _, run = self._fake_run(
            ytdlp_rc=1,
            ytdlp_err="ERROR: [twitter] 123: No video could be found in this tweet",
            gallery_rc=1, gallery_err="[twitter][error] Not found")
        with patch.object(memedl.subprocess, "run", run):
            res, got = memedl.fetch_x(TWEET, self.tmp)
        self.assertEqual(got, [])
        self.assertIsNotNone(res)
        self.assertIn("Not found", res.stderr)
        self.assertNotIn("No video", res.stderr)

    def test_vraie_erreur_ytdlp_reste_journalisee_en_fail(self):
        lines = self._capture_logs()
        _, run = self._fake_run(
            ytdlp_rc=1, ytdlp_err="ERROR: [twitter] 123: Protected tweet",
            gallery_rc=1, gallery_err="[twitter][error] Not found")
        with patch.object(memedl.subprocess, "run", run):
            memedl.fetch_x(TWEET, self.tmp)
        self.assertTrue([l for l in lines if "YTDLP FAIL" in l])


if __name__ == "__main__":
    unittest.main()
