#!/usr/bin/env python3
"""Une alerte de renommage part sur ntfy, au plus une fois par cooldown."""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("MEMEDL_DIR", tempfile.mkdtemp(prefix="memedl-alert-test-"))
memedl = importlib.import_module("memedl")


class FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AlertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memedl-alert-token-")
        self.token = Path(self.tmp.name) / "ntfy.token"
        self.token.write_text("jeton-test\n")
        self.saved = (memedl.NTFY_URL, memedl.NTFY_TOPIC, memedl.NTFY_TOKEN_FILE,
                      memedl.LAST_ALERT_AT)
        memedl.NTFY_URL = "https://ntfy.example"
        memedl.NTFY_TOPIC = "memes"
        memedl.NTFY_TOKEN_FILE = str(self.token)
        memedl.LAST_ALERT_AT = 0.0
        patcher = patch.object(memedl, "log", lambda *a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        (memedl.NTFY_URL, memedl.NTFY_TOPIC, memedl.NTFY_TOKEN_FILE,
         memedl.LAST_ALERT_AT) = self.saved
        self.tmp.cleanup()

    def test_publie_sur_le_topic_avec_le_jeton(self):
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = req.data.decode()
            return FakeResp()

        with patch.object(memedl.urllib.request, "urlopen", fake_urlopen):
            self.assertTrue(memedl.send_alert("MemeDL: test"))
            self.assertEqual(captured["url"], "https://ntfy.example/memes")
            self.assertEqual(captured["auth"], "Bearer jeton-test")
            self.assertEqual(captured["body"], "MemeDL: test")

    def test_cooldown_puis_force(self):
        calls = []
        with patch.object(memedl.urllib.request, "urlopen",
                          lambda *a, **k: calls.append(1) or FakeResp()):
            self.assertTrue(memedl.send_alert("premier"))
            self.assertFalse(memedl.send_alert("deuxieme"))
            self.assertTrue(memedl.send_alert("urgent", force=True))
        self.assertEqual(len(calls), 2)

    def test_sans_configuration_ne_fait_rien(self):
        memedl.NTFY_URL = ""
        with patch.object(memedl.urllib.request, "urlopen") as urlopen:
            self.assertFalse(memedl.send_alert("MemeDL: test"))
            urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
