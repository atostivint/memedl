#!/usr/bin/env python3
"""Echec de telechargement Instagram -> alerte ntfy immediate (sans cooldown)."""
import importlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-ig-alert-test-"))
memedl = importlib.import_module("memedl")


class StopLoop(Exception):
    pass


class FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class IngestAlertTest(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.saved_queue = list(memedl.QUEUE)
        self.saved_stats = dict(memedl.STATS)
        memedl.QUEUE[:] = []
        memedl.STATS.update({"ok": 0, "fail": 0, "running": None})
        memedl.HASHES_READY.set()
        patcher = patch.object(memedl, "log", lambda msg: self.logs.append(msg))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        memedl.QUEUE[:] = self.saved_queue
        memedl.STATS.clear()
        memedl.STATS.update(self.saved_stats)

    def run_one_job(self, url):
        """Execute une seule iteration du worker puis arrete la boucle."""
        memedl.QUEUE[:] = [(url, memedl.slug(url), "2026-12-26")]

        def stop(_):
            raise StopLoop()

        with patch.object(memedl.time, "sleep", stop):
            with self.assertRaises(StopLoop):
                memedl.worker()

    def test_host_matching(self):
        self.assertTrue(memedl.is_instagram("https://instagram.com/p/abc/"))
        self.assertTrue(memedl.is_instagram("https://www.instagram.com/p/abc/"))
        self.assertTrue(memedl.is_instagram("https://m.instagram.com/p/abc/"))
        self.assertTrue(memedl.is_instagram("HTTPS://WWW.INSTAGRAM.COM/p/abc/"))
        self.assertFalse(memedl.is_instagram("https://notinstagram.com/p/abc/"))
        self.assertFalse(memedl.is_instagram("https://instagram.com.evil.test/p/abc/"))
        self.assertFalse(memedl.is_instagram("https://cdninstagram.com/p/abc/"))
        self.assertFalse(memedl.is_instagram("https://www.reddit.com/r/x/"))

    def test_sanitize_strips_urls_and_caps_length(self):
        raw = ("ERROR: HTTP redirect to home page (https://www.instagram.com/)\n"
               "  second   line")
        clean = memedl.sanitize_alert_reason(raw)
        self.assertEqual(clean, "ERROR: HTTP redirect to home page ( second line")
        self.assertNotIn("http://", clean)
        self.assertNotIn("https://", clean)
        self.assertNotIn("\n", clean)
        self.assertEqual(memedl.sanitize_alert_reason("https://example.test/x"), "")
        long = "a" * 500
        self.assertEqual(len(memedl.sanitize_alert_reason(long)), 160)

    def test_sanitize_keeps_normal_reason_readable(self):
        self.assertEqual(memedl.sanitize_alert_reason("HTTP redirect to home page"),
                         "HTTP redirect to home page")

    def test_sanitize_upper_schemeless_and_truncated_urls(self):
        cases = [
            ("HTTPS://WWW.INSTAGRAM.COM/p/x failed", "failed"),
            ("login failed www.instagram.com/p/x", "login failed"),
            ("see instagram.com/p/x now", "see now"),
            ("lone https:// here", "lone here"),
            ("https://", ""),
            ("truncated https://", "truncated"),
            ("mixed HTTP://example.test/a HTTP://example.test/b", "mixed"),
        ]
        for raw, expected in cases:
            clean = memedl.sanitize_alert_reason(raw)
            self.assertEqual(clean, expected, raw)
            for bad in ("http", "www.", "instagram.com"):
                self.assertNotIn(bad, clean.lower(), raw)

    def test_sanitize_redacts_cookie_and_token_values(self):
        clean = memedl.sanitize_alert_reason(
            "Cookie: sessionid=abc123; csrftoken=zzz999\nHTTP redirect to home page")
        self.assertEqual(clean, "HTTP redirect to home page")
        self.assertNotIn("abc123", clean)
        self.assertNotIn("zzz999", clean)

        clean = memedl.sanitize_alert_reason("Authorization: Bearer topsecret")
        self.assertEqual(clean, "")
        self.assertNotIn("topsecret", clean)

        clean = memedl.sanitize_alert_reason(
            "failed token=tok123 sessionid=sid456 password=pw789 "
            "csrfmiddlewaretoken=csrf000 TOKEN=UP999")
        for secret in ("tok123", "sid456", "pw789", "csrf000", "UP999"):
            self.assertNotIn(secret, clean)
        self.assertTrue(clean.startswith("failed "))
        self.assertIn("[redacted]", clean)

    def test_standard_fail_alerts_once_with_force(self):
        url = "https://www.instagram.com/p/ABC123/"
        stderr = ("ERROR: HTTP redirect to home page (https://www.instagram.com/)\n"
                  "[instagram] retry 2")
        res = memedl._FetchResult(1, stderr)
        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl, "send_alert", return_value=True) as alert:
            self.run_one_job(url)
        alert.assert_called_once()
        text = alert.call_args.args[0]
        self.assertTrue(alert.call_args.kwargs.get("force"))
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("instagram.com", text)
        self.assertIn("HTTP redirect to home page", text)
        self.assertTrue(text.startswith("MemeDL: echec telechargement Instagram ("))
        self.assertEqual(memedl.STATS["fail"], 1)
        self.assertTrue(any(line.startswith("FAIL ") for line in self.logs))

    def test_standard_fail_without_stderr_uses_fallback_reason(self):
        url = "https://instagram.com/p/EMPTY/"
        res = memedl._FetchResult(1, "")
        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl, "send_alert", return_value=True) as alert:
            self.run_one_job(url)
        alert.assert_called_once()
        text = alert.call_args.args[0]
        self.assertIn("no media returned", text)
        self.assertTrue(alert.call_args.kwargs.get("force"))

    def test_timeout_alerts_once_with_force(self):
        url = "https://instagram.com/reel/XYZ/"
        exc = subprocess.TimeoutExpired("gallery-dl", 300)
        with patch.object(memedl, "gallery_fetch", side_effect=exc), \
                patch.object(memedl, "send_alert", return_value=True) as alert:
            self.run_one_job(url)
        alert.assert_called_once()
        text = alert.call_args.args[0]
        self.assertIn("timeout", text)
        self.assertFalse(any(s in text for s in ("http://", "https://", "\n")))
        self.assertTrue(alert.call_args.kwargs.get("force"))
        self.assertEqual(memedl.STATS["fail"], 1)
        self.assertIn("FAIL timeout " + url, self.logs)

    def test_non_instagram_failure_does_not_alert(self):
        url = "https://www.reddit.com/r/memes/comments/abc/title/"
        res = memedl._FetchResult(1, "ERROR: boom")
        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl, "send_alert", return_value=True) as alert:
            self.run_one_job(url)
        alert.assert_not_called()
        self.assertEqual(memedl.STATS["fail"], 1)

    def test_instagram_success_does_not_alert(self):
        url = "https://www.instagram.com/p/OK123/"
        src = Path("x.jpg")
        with patch.object(memedl, "gallery_fetch", return_value=(None, [src])), \
                patch.object(memedl, "place_media", return_value=None), \
                patch.object(memedl, "save_sent_dates"), \
                patch.object(memedl, "remember"), \
                patch.object(memedl, "send_alert", return_value=True) as alert:
            self.run_one_job(url)
        alert.assert_not_called()
        self.assertEqual(memedl.STATS["ok"], 1)
        self.assertEqual(memedl.STATS["fail"], 0)

    def test_failure_bypasses_cooldown_even_after_recent_alert(self):
        tmp = tempfile.TemporaryDirectory(prefix="memedl-ig-token-")
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / "ntfy.token"
        token.write_text("jeton-test\n")
        saved = (memedl.NTFY_URL, memedl.NTFY_TOPIC, memedl.NTFY_TOKEN_FILE,
                 memedl.LAST_ALERT_AT)
        self.addCleanup(lambda: setattr(memedl, "NTFY_URL", saved[0]))
        self.addCleanup(lambda: setattr(memedl, "NTFY_TOPIC", saved[1]))
        self.addCleanup(lambda: setattr(memedl, "NTFY_TOKEN_FILE", saved[2]))
        self.addCleanup(lambda: setattr(memedl, "LAST_ALERT_AT", saved[3]))
        memedl.NTFY_URL = "https://ntfy.example"
        memedl.NTFY_TOPIC = "memes"
        memedl.NTFY_TOKEN_FILE = str(token)
        memedl.LAST_ALERT_AT = time.monotonic()  # alerte renamer tout juste partie
        url = "https://www.instagram.com/p/RECENT/"
        res = memedl._FetchResult(1, "ERROR: login required https://www.instagram.com/")
        captured = []

        def fake_urlopen(req, timeout=0):
            captured.append(req.data.decode())
            return FakeResp()

        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl.urllib.request, "urlopen", fake_urlopen):
            self.run_one_job(url)
        self.assertEqual(len(captured), 1)
        body = captured[0]
        self.assertIn("login required", body)
        self.assertFalse(any(s in body for s in ("http://", "https://", "\n")))

    def test_alert_exception_does_not_crash_worker(self):
        url = "https://instagram.com/p/CRASH/"
        res = memedl._FetchResult(1, "ERROR: boom")
        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl, "send_alert", side_effect=RuntimeError("boom")):
            self.run_one_job(url)
        self.assertEqual(memedl.STATS["fail"], 1)
        self.assertTrue(any(line.startswith("FAIL ") for line in self.logs))

    def test_empty_reason_fallback_text(self):
        with patch.object(memedl, "send_alert", return_value=True) as alert:
            self.assertTrue(memedl.notify_instagram_failure("https://www.instagram.com/p/x/"))
        alert.assert_called_once_with("MemeDL: echec telechargement Instagram", force=True)

    def configure_ntfy(self):
        tmp = tempfile.TemporaryDirectory(prefix="memedl-ig-token-")
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / "ntfy.token"
        token.write_text("jeton-test\n")
        saved = (memedl.NTFY_URL, memedl.NTFY_TOPIC, memedl.NTFY_TOKEN_FILE,
                 memedl.LAST_ALERT_AT)
        for attr, value in zip(("NTFY_URL", "NTFY_TOPIC", "NTFY_TOKEN_FILE",
                                "LAST_ALERT_AT"), saved):
            self.addCleanup(setattr, memedl, attr, value)
        memedl.NTFY_URL = "https://ntfy.example"
        memedl.NTFY_TOPIC = "memes"
        memedl.NTFY_TOKEN_FILE = str(token)
        memedl.LAST_ALERT_AT = 0.0

    def test_forced_alerts_each_deliver_and_do_not_advance_cooldown(self):
        self.configure_ntfy()
        captured = []

        def fake_urlopen(req, timeout=0):
            captured.append(req.data.decode())
            return FakeResp()

        with patch.object(memedl.urllib.request, "urlopen", fake_urlopen):
            self.assertTrue(memedl.send_alert("MemeDL: force 1", force=True))
            self.assertEqual(memedl.LAST_ALERT_AT, 0.0)
            self.assertTrue(memedl.send_alert("MemeDL: force 2", force=True))
            self.assertEqual(memedl.LAST_ALERT_AT, 0.0)
        self.assertEqual(len(captured), 2)

    def test_forced_instagram_alert_does_not_suppress_renamer_alert(self):
        self.configure_ntfy()
        captured = []

        def fake_urlopen(req, timeout=0):
            captured.append(req.data.decode())
            return FakeResp()

        url = "https://www.instagram.com/p/FAIL/"
        res = memedl._FetchResult(1, "ERROR: HTTP redirect to home page")
        with patch.object(memedl, "gallery_fetch", return_value=(res, [])), \
                patch.object(memedl.urllib.request, "urlopen", fake_urlopen):
            self.run_one_job(url)
            self.assertEqual(len(captured), 1)
            self.assertEqual(memedl.LAST_ALERT_AT, 0.0)
            # Alerte renamer ordinaire juste apres : ne doit pas etre bloquee.
            self.assertTrue(memedl.send_alert("MemeDL: renommage en echec"))
            self.assertEqual(len(captured), 2)
            # Le cooldown ordinaire continue de bloquer les repetitions.
            self.assertFalse(memedl.send_alert("MemeDL: renommage en echec bis"))
        self.assertEqual(len(captured), 2)
        self.assertIn("Instagram", captured[0])
        self.assertEqual(captured[1], "MemeDL: renommage en echec")


if __name__ == "__main__":
    unittest.main()
