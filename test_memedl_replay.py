"""Tests hors-ligne de replay_failed.py (fixtures synthétiques uniquement)."""
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import replay_failed as mod

T0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc).timestamp()


class FakeClock:
    def __init__(self, start=T0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeResponse:
    def __init__(self, status=202, body=b"queued\n"):
        self.status = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        if n is None or n < 0:
            return self.body
        return self.body[:n]

    def getcode(self):
        return self.status


LOG_FIXTURE = """\
2026-12-27 10:00:00 queued https://www.instagram.com/p/AAA/?igsh=1 (envoye le 2026-12-26)
2026-12-27 10:00:01 fetch https://www.instagram.com/p/AAA/?igsh=1
2026-12-27 10:00:02 FAIL Instagram rate limited
2026-12-27 10:01:00 fetch https://x.com/user/status/111
2026-12-27 10:01:05 FAIL timeout https://x.com/user/status/111
2026-12-27 10:02:00 fetch https://www.reddit.com/r/x/comments/abc/
2026-12-27 10:02:03 FAIL no media returned
2026-12-27 10:03:00 queued https://x.com/user/status/222 (envoye le 2026-12-27)
2026-12-27 10:03:01 fetch https://x.com/user/status/222
2026-12-27 10:03:02 OK 1/1 file(s) https://x.com/user/status/222 -> 2026-12-27/
2026-12-27 10:04:00 HASH FAIL something unrelated
"""


class LogParsingTest(unittest.TestCase):
    def test_paires_fetch_fail_et_ok_ignore(self):
        failures, sent = mod.parse_log(LOG_FIXTURE)
        urls = [u for u, _ in failures]
        self.assertEqual(urls, [
            "https://www.instagram.com/p/AAA/?igsh=1",
            "https://x.com/user/status/111",
            "https://www.reddit.com/r/x/comments/abc/",
        ])
        # OK et HASH FAIL ne produisent pas de faux échec.
        self.assertNotIn("https://x.com/user/status/222", urls)
        # Date d'envoi récupérée depuis la ligne queued.
        self.assertEqual(sent["https://www.instagram.com/p/AAA"],
                         "2026-12-26")
        self.assertEqual(sent["https://x.com/user/status/222"], "2026-12-27")

    def test_fetch_sans_fail_ou_fail_sans_fetch(self):
        text = (
            "2026-12-27 10:00:00 fetch https://x.com/a/status/1\n"
            "2026-12-27 10:00:01 OK 1/1 file(s) x\n"
            "2026-12-27 10:00:02 FAIL orphelin\n"
        )
        failures, _ = mod.parse_log(text)
        self.assertEqual(failures, [])

    def test_timestamps_et_ordre_sources(self):
        failures, sent = mod.parse_log(LOG_FIXTURE)
        cands = mod.candidates_from_sources(
            failures, sent, [], seen=set(), sites="all", order="newest")
        self.assertEqual([c.key for c in cands], [
            "https://www.reddit.com/r/x/comments/abc",
            "https://x.com/user/status/111",
            "https://www.instagram.com/p/AAA",
        ])
        self.assertEqual(cands[2].sent_at, "2026-12-26")
        old = mod.candidates_from_sources(
            failures, sent, [], seen=set(), sites="all", order="oldest")
        self.assertEqual([c.key for c in old], [
            "https://www.instagram.com/p/AAA",
            "https://x.com/user/status/111",
            "https://www.reddit.com/r/x/comments/abc",
        ])


class CandidateFilteringTest(unittest.TestCase):
    def _failed(self):
        text = (
            "2026-12-27 10:00:00 fetch https://www.instagram.com/p/ABC/?utm=1\n"
            "2026-12-27 10:00:01 FAIL boom\n"
            "2026-12-27 10:01:00 fetch https://www.instagram.com/p/ABC\n"
            "2026-12-27 10:01:01 FAIL boom\n"
            "2026-12-27 10:02:00 fetch https://www.instagram.com/p/SEEN/\n"
            "2026-12-27 10:02:01 FAIL boom\n"
            "2026-12-27 10:03:00 fetch https://www.reddit.com/r/a/comments/1/\n"
            "2026-12-27 10:03:01 FAIL boom\n"
            "2026-12-27 10:04:00 fetch https://x.com/u/status/9?s=20\n"
            "2026-12-27 10:04:01 FAIL boom\n"
        )
        return mod.parse_log(text)

    def test_dedup_query_slash_et_exclusion_seen(self):
        failures, sent = self._failed()
        seen = {"https://www.instagram.com/p/SEEN"}
        cands = mod.candidates_from_sources(
            failures, sent, [], seen=seen, sites="all", order="oldest")
        keys = [c.key for c in cands]
        self.assertEqual(len(cands), 3)
        self.assertEqual(keys.count("https://www.instagram.com/p/ABC"), 1)
        self.assertNotIn("https://www.instagram.com/p/SEEN", keys)
        self.assertIn("https://x.com/u/status/9", keys)

    def test_reddit_exclu_par_defaut_et_configurable(self):
        failures, sent = self._failed()
        seen = {"https://www.instagram.com/p/SEEN"}
        default = mod.candidates_from_sources(failures, sent, [], seen=seen)
        self.assertEqual({c.site for c in default}, {"instagram", "x"})
        self.assertFalse(any(c.site == "reddit" for c in default))
        with_reddit = mod.candidates_from_sources(
            failures, sent, [], seen=seen, sites="instagram,x,reddit")
        self.assertTrue(any(c.site == "reddit" for c in with_reddit))
        only_reddit = mod.candidates_from_sources(
            failures, sent, [], seen=seen, sites="reddit")
        self.assertEqual({c.site for c in only_reddit}, {"reddit"})

    def test_load_seen_fichier_absent_ou_normalise(self):
        self.assertEqual(mod.load_seen("/chemin/inexistant/seen.txt"), set())
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "seen.txt"
            p.write_text("https://x.com/a/status/1/?q=1\n\n")
            self.assertEqual(mod.load_seen(p), {"https://x.com/a/status/1"})


class NtfyTest(unittest.TestCase):
    FIXTURE = [
        '{"event":"open","id":"o1"}',
        '{"event":"message","id":"bot","tags":["memedl-bot"],'
        '"message":"https://x.com/u/status/1"}',
        '{"event":"message","id":"alert","title":"MemeDL",'
        '"tags":["warning"],"message":"https://x.com/u/status/2"}',
        '{"event":"message","id":"cmd","message":"/status '
        'https://x.com/u/status/3"}',
        '{"event":"message","id":"cmd2","message":"/rename"}',
        'pas du json',
        '{"event":"message","id":"m1","time":1798365600,'
        '"message":"regarde https://x.com/u/status/42). et voila"}',
        '{"event":"message","id":"m2","time":1798365660,'
        '"message":"https://www.instagram.com/p/XYZ/! "}',
        '{"event":"message","id":"m3","time":1798365720,'
        '"message":"texte avec https://x.com/ignore/status/9",'
        '"click":"https://www.instagram.com/p/CLICK/"}',
        '{"event":"message","id":"m4","time":1798365780,'
        '"message":"deux https://x.com/a/status/1 puis https://x.com/b/status/2"}',
    ]

    def test_parse_ignore_bot_alert_command_et_extrait_url(self):
        entries = mod.parse_ntfy_lines(self.FIXTURE)
        urls = [u for u, _, _ in entries]
        # Comme memedl-ntfy : click http(s) prioritaire, sinon TOUTES les URL
        # du message ; ponctuation finale retirée.
        self.assertEqual(urls, [
            "https://x.com/u/status/42",
            "https://www.instagram.com/p/XYZ/",
            "https://www.instagram.com/p/CLICK/",
            "https://x.com/a/status/1",
            "https://x.com/b/status/2",
        ])
        self.assertEqual(entries[0][2], "2026-12-27")
        self.assertTrue(all(ts > 0 for _, ts, _ in entries))

    def test_ntfy_malforme_et_time_zero_sans_crash_ni_1970(self):
        lines = [
            '{"event":"message","id":"bad1","time":1798365600,'
            '"message":123,"click":456}',
            '{"event":"message","id":"bad2","time":"nope",'
            '"message":["pas","str"],"click":{"x":1}}',
            '{"event":"message","id":"bad3","time":0,'
            '"message":"https://x.com/u/status/5"}',
            '{"event":"message","id":"bad4","time":-12,'
            '"message":"https://x.com/u/status/6"}',
            '{"event":"message","id":"bad5","time":0,'
            '"message":null,"click":null}',
        ]
        entries = mod.parse_ntfy_lines(lines)
        self.assertEqual([u for u, _, _ in entries], [
            "https://x.com/u/status/5",
            "https://x.com/u/status/6",
        ])
        # time <= 0 : pas de X-Sent-At 1970.
        self.assertEqual([day for _, _, day in entries], ["", ""])
        self.assertEqual(mod.event_day({"time": 0}), "")
        self.assertEqual(mod.event_day({"time": -1}), "")
        self.assertEqual(mod.event_day({"time": "nan"}), "")
        self.assertEqual(mod.event_day({"time": None}), "")
        cands = mod.candidates_from_sources(
            [], {}, entries, seen=set(), sites="all")
        self.assertTrue(all(c.sent_at == "" for c in cands))
        self.assertEqual(mod.ntfy_event_urls(
            {"event": "message", "message": 42, "click": 7}), [])

    def test_fetch_ntfy_requete_et_entete_sans_fuite(self):
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
            return FakeResponse(200, b'{"event":"message","id":"1",'
                                     b'"message":"https://x.com/u/status/7"}\n')

        base = "https://ntfy.example.invalid"
        with tempfile.TemporaryDirectory() as td:
            tok = Path(td) / "tok"
            tok.write_text("NTFY_SECRET_TOKEN\n")
            with mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
                entries = mod.fetch_ntfy(base, "topic", str(tok))
        self.assertEqual(entries[0][0], "https://x.com/u/status/7")
        self.assertEqual(captured["url"],
                         f"{base}/topic/json?poll=1&since=all")
        self.assertEqual(captured["headers"]["authorization"],
                         "Bearer NTFY_SECRET_TOKEN")
        self.assertNotIn("NTFY_SECRET_TOKEN", repr(entries))

    def test_fetch_ntfy_cache_indisponible_ou_jeton_absent(self):
        logs = []
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "absent")
            self.assertEqual(
                mod.fetch_ntfy("https://ntfy.example.invalid", "t", missing,
                               log_func=logs.append), [])
            self.assertTrue(any("ntfy" in l for l in logs))
        with mock.patch.object(mod.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("offline")):
            logs2 = []
            self.assertEqual(
                mod.fetch_ntfy("https://ntfy.example.invalid", "t",
                               log_func=logs2.append), [])
            self.assertTrue(any("indisponible" in l for l in logs2))
        # URL/topic vides : désactivé sans requête.
        self.assertEqual(mod.fetch_ntfy("", "t"), [])


class StateTest(unittest.TestCase):
    def test_save_atomique_et_chargement_resilient(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "sub" / "replay-state.json"
            st = mod.ReplayState()
            st.replayed.add("https://x.com/a/status/1")
            st.last_attempts["https://x.com/a/status/1"] = "2026-12-27T12:00:00Z"
            st.last_attempt_ts = T0
            st.hour_window = mod.utc_hour_window(T0)
            st.hour_count = 3
            st.day_window = mod.utc_day_window(T0)
            st.day_count = 4
            st.consecutive_failures = 1
            st.last_run = mod.iso_utc(T0)
            mod.save_state(state_file, st)
            raw = json.loads(state_file.read_text())
            self.assertEqual(raw["replayed"], ["https://x.com/a/status/1"])
            self.assertEqual(raw["hour_count"], 3)
            self.assertEqual(raw["day_count"], 4)
            self.assertEqual(raw["consecutive_failures"], 1)
            self.assertEqual(list(Path(td, "sub").glob("*.tmp")), [])
            loaded = mod.load_state(state_file)
            self.assertIn("https://x.com/a/status/1", loaded.replayed)
            self.assertEqual(loaded.last_attempt_ts, T0)
            # Fichier corrompu / absent => état neuf.
            state_file.write_text("{corrompu")
            fresh = mod.load_state(state_file)
            self.assertEqual(fresh.replayed, set())
            self.assertEqual(fresh.hour_count, 0)
            self.assertEqual(mod.load_state(Path(td) / "autre.json").replayed, set())

    def test_roll_windows_utc(self):
        st = mod.ReplayState()
        mod.roll_windows(st, T0)
        st.hour_count = 5
        st.day_count = 7
        mod.roll_windows(st, T0 + 60)
        self.assertEqual((st.hour_count, st.day_count), (5, 7))
        mod.roll_windows(st, T0 + 3600)
        self.assertEqual((st.hour_count, st.day_count), (0, 7))
        mod.roll_windows(st, T0 + 86400)
        self.assertEqual((st.hour_count, st.day_count), (0, 0))


class DryRunTest(unittest.TestCase):
    def test_dry_run_zero_post_et_compteurs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text(LOG_FIXTURE)
            seenf = root / "seen.txt"
            seenf.write_text("https://x.com/user/status/111\n")
            statef = root / ".state" / "replay-state.json"
            out = io.StringIO()
            with mock.patch.object(mod.urllib.request, "urlopen",
                                   side_effect=AssertionError("POST interdit")):
                with contextlib.redirect_stdout(out):
                    rc = mod.main([
                        "--log", str(logf), "--seen", str(seenf),
                        "--state", str(statef), "--dry-run",
                        "--token-file", str(root / "absent-token"),
                    ])
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("dry-run: 1 candidat(s)", text)
            self.assertIn("instagram=1", text)
            self.assertIn("heure: 0/20", text)
            self.assertIn("jour: 0/30", text)
            self.assertIn("aucun POST", text)
            self.assertFalse(statef.exists())
            self.assertNotIn("https://www.instagram.com", text)

    def test_dry_run_avec_etat_existant_ne_modifie_pas(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text(LOG_FIXTURE)
            statef = root / "replay-state.json"
            st = mod.ReplayState()
            st.replayed.add("https://www.instagram.com/p/AAA")
            st.hour_window = mod.utc_hour_window(T0)
            st.hour_count = 2
            st.day_window = mod.utc_day_window(T0)
            st.day_count = 3
            statef.write_text(json.dumps(st.to_dict()))
            before = statef.read_text()
            out = io.StringIO()
            with mock.patch.object(mod, "utc_hour_window", return_value=st.hour_window), \
                    mock.patch.object(mod, "utc_day_window", return_value=st.day_window):
                with contextlib.redirect_stdout(out):
                    rc = mod.main(["--log", str(logf), "--seen", str(root / "none"),
                                   "--state", str(statef), "--dry-run"])
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("1 deja soumis, 1 a soumettre", text)
            self.assertNotIn("https://www.instagram.com", text)
            self.assertNotIn("https://x.com", text)
            self.assertIn("heure: 2/20", text)
            self.assertIn("jour: 3/30", text)
            self.assertEqual(statef.read_text(), before)

    def test_dry_run_verbose_hosts(self):
        cands = mod.candidates_from_sources(
            [("https://x.com/u/status/1", 1.0),
             ("https://www.instagram.com/p/A", 2.0)],
            {}, [], seen=set(), sites="all")
        st = mod.ReplayState()
        lines = "\n".join(mod.dry_run_report(cands, st, 20, 30, now=T0,
                                             verbose_hosts=True))
        self.assertIn("hotes: www.instagram.com=1, x.com=1", lines)
        self.assertNotIn("status/1", lines)

    def test_dry_run_avec_ntfy_uniquement_get_sans_etat(self):
        requests = []

        def fake_urlopen(req, timeout=0):
            requests.append((req.get_method(), req.full_url))
            self.assertEqual(req.get_method(), "GET")
            body = (b'{"event":"message","id":"n1","time":1798365600,'
                    b'"message":"https://x.com/u/status/77"}\n')
            return FakeResponse(200, body)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok = root / "ntfy.tok"
            tok.write_text("NTFY_SECRET_410\n")
            statef = root / "state.json"
            out = io.StringIO()
            with mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
                with contextlib.redirect_stdout(out):
                    rc = mod.main([
                        "--log", str(root / "absent.log"),
                        "--seen", str(root / "absent-seen"),
                        "--state", str(statef),
                        "--dry-run",
                        "--ntfy-url", "https://ntfy.example.invalid",
                        "--ntfy-topic", "memes",
                        "--ntfy-token-file", str(tok),
                    ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(requests), 1)
            self.assertTrue(requests[0][0] == "GET")
            self.assertIn("/memes/json?poll=1&since=all", requests[0][1])
            self.assertFalse(statef.exists())
            text = out.getvalue()
            self.assertIn("dry-run: 1 candidat(s)", text)
            self.assertIn("x=1", text)
            self.assertNotIn("NTFY_SECRET_410", text)
            self.assertNotIn("https://x.com", text)


class ReplayTest(unittest.TestCase):
    def _cands(self, *specs):
        # specs: (key, ts) ; sites variés.
        failed = [(key, ts) for key, ts in specs]
        return mod.candidates_from_sources(failed, {}, [], seen=set(),
                                           sites="all", order="oldest")

    def test_delai_entre_deux_posts(self):
        cands = self._cands(
            ("https://www.instagram.com/p/A", T0),
            ("https://www.instagram.com/p/B", T0 + 1),
        )
        clock = FakeClock(T0)
        calls = []

        def poster(url, token, sent_at):
            calls.append((url, clock.now))
            return True, "202 queued"

        st = mod.ReplayState()
        res = mod.run_replay(cands, state=st, delay=180, poster=poster,
                             clock=clock, sleep=clock.sleep, token="SECRET",
                             log_func=lambda m: None)
        self.assertEqual(res["submitted"], 2)
        self.assertEqual(res["stop_reason"], "done")
        self.assertEqual(clock.sleeps, [180.0])
        self.assertEqual(calls[1][1] - calls[0][1], 180.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(st.hour_count, 2)
        self.assertEqual(st.day_count, 2)
        self.assertEqual(st.consecutive_failures, 0)

    def test_plafond_horaire(self):
        cands = self._cands(*[(f"https://x.com/u/status/{i}", T0 + i)
                              for i in range(1, 5)])
        clock = FakeClock(T0)
        calls = []
        st = mod.ReplayState()
        res = mod.run_replay(
            cands, state=st, delay=0, max_per_hour=2, max_per_day=10,
            poster=lambda u, t, s: calls.append(u) or (True, "202 queued"),
            clock=clock, sleep=clock.sleep, token="S", log_func=lambda m: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["stop_reason"], "hourly_cap")
        self.assertEqual(st.hour_count, 2)

    def test_plafond_horaire_roule_a_l_heure_suivante(self):
        cands = self._cands(*[(f"https://x.com/u/status/{i}", T0 + i)
                              for i in range(1, 5)])
        st = mod.ReplayState()
        st.replayed.add("https://x.com/u/status/1")
        st.hour_window = mod.utc_hour_window(T0)
        st.hour_count = 2
        st.day_window = mod.utc_day_window(T0)
        st.day_count = 2
        clock = FakeClock(T0 + 3600)
        calls = []
        res = mod.run_replay(
            cands, state=st, delay=0, max_per_hour=3, max_per_day=10,
            poster=lambda u, t, s: calls.append(u) or (True, "202 queued"),
            clock=clock, sleep=clock.sleep, token="S", log_func=lambda m: None)
        self.assertEqual(len(calls), 3)
        self.assertEqual(st.hour_count, 3)
        self.assertEqual(st.day_count, 5)
        self.assertEqual(res["stop_reason"], "done")

    def test_plafond_journalier(self):
        cands = self._cands(*[(f"https://x.com/u/status/{i}", T0 + i)
                              for i in range(1, 5)])
        clock = FakeClock(T0)
        calls = []
        st = mod.ReplayState()
        res = mod.run_replay(
            cands, state=st, delay=0, max_per_hour=10, max_per_day=1,
            poster=lambda u, t, s: calls.append(u) or (True, "202 queued"),
            clock=clock, sleep=clock.sleep, token="S", log_func=lambda m: None)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["stop_reason"], "daily_cap")
        self.assertEqual(st.day_count, 1)

    def test_limit_et_persistance_reprise_sans_doublon(self):
        cands = self._cands(
            ("https://www.instagram.com/p/A", T0),
            ("https://www.instagram.com/p/B", T0 + 1),
            ("https://www.instagram.com/p/C", T0 + 2),
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "replay-state.json"
            calls1 = []
            clock1 = FakeClock(T0)
            res1 = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=0, limit=1,
                poster=lambda u, t, s: calls1.append(u) or (True, "202 queued"),
                clock=clock1, sleep=clock1.sleep, token="S",
                log_func=lambda m: None)
            self.assertEqual(calls1, ["https://www.instagram.com/p/A"])
            self.assertEqual(res1["stop_reason"], "limit")
            saved = json.loads(state_path.read_text())
            self.assertIn("https://www.instagram.com/p/A", saved["replayed"])

            # Reprise : le délai est respecté depuis last_attempt_ts et A
            # n'est pas renvoyé.
            calls2 = []
            clock2 = FakeClock(T0 + 100)
            res2 = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=180,
                poster=lambda u, t, s: calls2.append(u) or (True, "202 queued"),
                clock=clock2, sleep=clock2.sleep, token="S",
                log_func=lambda m: None)
            self.assertEqual(calls2, ["https://www.instagram.com/p/B",
                                      "https://www.instagram.com/p/C"])
            self.assertEqual(clock2.sleeps, [80.0, 180.0])
            self.assertEqual(res2["skipped_replayed"], 1)
            self.assertEqual(res2["submitted"], 2)
            saved2 = json.loads(state_path.read_text())
            self.assertEqual(len(saved2["replayed"]), 3)
            self.assertEqual(saved2["consecutive_failures"], 0)
            self.assertTrue(saved2["last_run"].endswith("Z"))

            # Troisième passage : tout est déjà rejoué, zéro POST.
            calls3 = []
            res3 = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=0,
                poster=lambda u, t, s: calls3.append(u) or (True, "202 queued"),
                clock=FakeClock(T0 + 1000), sleep=lambda s: None, token="S",
                log_func=lambda m: None)
            self.assertEqual(calls3, [])
            self.assertEqual(res3["skipped_replayed"], 3)
            self.assertEqual(res3["attempts"], 0)

    def test_rejoue_si_fail_plus_recent_que_derniere_tentative(self):
        key = "https://x.com/u/status/1"
        # FAIL logué 100 s APRÈS la dernière tentative (202) -> à rejouer.
        newer = self._cands((key, T0 + 100))
        st = mod.ReplayState()
        st.replayed.add(key)
        st.last_attempts[key] = mod.iso_utc(T0)
        calls = []
        res = mod.run_replay(
            newer, state=st, delay=0, token="S",
            poster=lambda u, t, s: calls.append(u) or (True, "202 queued"),
            clock=FakeClock(T0 + 200), sleep=lambda s: None,
            log_func=lambda m: None)
        self.assertEqual(calls, [key])
        self.assertEqual(res["submitted"], 1)
        self.assertEqual(res["skipped_replayed"], 0)
        self.assertIn(key, st.replayed)
        self.assertGreater(mod.iso_to_ts(st.last_attempts[key]), T0)

        # FAIL plus ancien (ou égal) : aucun nouveau FAIL -> ignoré.
        for ts in (T0 - 50, T0):
            old = self._cands((key, ts))
            st2 = mod.ReplayState()
            st2.replayed.add(key)
            st2.last_attempts[key] = mod.iso_utc(T0)
            calls2 = []
            res2 = mod.run_replay(
                old, state=st2, delay=0, token="S",
                poster=lambda u, t, s: calls2.append(u) or (True, "202"),
                clock=FakeClock(T0 + 200), sleep=lambda s: None,
                log_func=lambda m: None)
            self.assertEqual(calls2, [])
            self.assertEqual(res2["skipped_replayed"], 1)
            self.assertEqual(res2["attempts"], 0)

    def test_attente_bornee_si_horloge_ou_timestamp_futur(self):
        key = "https://x.com/u/status/1"
        cands = self._cands((key, T0))
        st = mod.ReplayState()
        st.last_attempt_ts = T0 + 3600  # plus tard que l'horloge
        clock = FakeClock(T0)
        calls = []
        res = mod.run_replay(
            cands, state=st, delay=180, token="S",
            poster=lambda u, t, s: calls.append((u, clock.now)) or (True, "202"),
            clock=clock, sleep=clock.sleep, log_func=lambda m: None)
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [180.0])
        self.assertEqual(calls[0][1], T0 + 180)
        self.assertEqual(res["stop_reason"], "done")

    def test_delai_traverse_minuit_utc_et_roule_compteurs(self):
        end = datetime(2026, 12, 27, 23, 59, 30,
                       tzinfo=timezone.utc).timestamp()
        cands = self._cands(("https://x.com/u/status/1", end))
        st = mod.ReplayState()
        st.last_attempt_ts = end - 30
        st.hour_window = mod.utc_hour_window(end)
        st.hour_count = 19
        st.day_window = mod.utc_day_window(end)
        st.day_count = 29
        clock = FakeClock(end)
        calls = []
        res = mod.run_replay(
            cands, state=st, delay=180, max_per_hour=20, max_per_day=30,
            token="S",
            poster=lambda u, t, s: calls.append(clock.now) or (True, "202"),
            clock=clock, sleep=clock.sleep, log_func=lambda m: None)
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [150.0])
        self.assertEqual(st.hour_window, "2026-12-28T00")
        self.assertEqual(st.day_window, "2026-12-28")
        self.assertEqual((st.hour_count, st.day_count), (1, 1))
        self.assertEqual(res["stop_reason"], "done")

    def test_echec_save_avant_premier_post_abandonne(self):
        cands = self._cands(("https://x.com/u/status/1", T0))
        calls = []
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            with mock.patch.object(mod, "save_state",
                                   side_effect=OSError("disque plein")):
                res = mod.run_replay(
                    cands, state=mod.ReplayState(), state_path=state_path,
                    delay=0, token="S",
                    poster=lambda u, t, s: calls.append(u) or (True, "202"),
                    clock=FakeClock(T0), sleep=lambda s: None,
                    log_func=lambda m: None)
        self.assertEqual(calls, [])
        self.assertEqual(res["attempts"], 0)
        self.assertEqual(res["stop_reason"], "state_error")
        self.assertIn("disque plein", res["state_error"])
        self.assertEqual(mod.exit_code_for(res["stop_reason"]), 6)

    def test_echec_save_en_cours_arrete_les_posts(self):
        cands = self._cands(
            ("https://x.com/u/status/1", T0),
            ("https://x.com/u/status/2", T0 + 1),
            ("https://x.com/u/status/3", T0 + 2),
        )
        calls = []
        # 1er save = vérification initiale OK, 2e = après le 1er POST -> échec.
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            with mock.patch.object(mod, "save_state",
                                   side_effect=[None, OSError("EIO")]):
                res = mod.run_replay(
                    cands, state=mod.ReplayState(), state_path=state_path,
                    delay=0, token="S",
                    poster=lambda u, t, s: calls.append(u) or (True, "202"),
                    clock=FakeClock(T0), sleep=lambda s: None,
                    log_func=lambda m: None)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(res["stop_reason"], "state_error")
        self.assertEqual(mod.exit_code_for(res["stop_reason"]), 6)

    def test_cinquieme_echec_dernier_candidat_reste_safety_stop(self):
        cands = self._cands(
            ("https://x.com/u/status/1", T0),
            ("https://x.com/u/status/2", T0 + 1),
        )
        calls = []
        st = mod.ReplayState()
        res = mod.run_replay(
            cands, state=st, delay=0, max_consecutive_failures=2,
            token="S",
            poster=lambda u, t, s: calls.append(u) or (False, "http 500"),
            clock=FakeClock(T0), sleep=lambda s: None,
            log_func=lambda m: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["stop_reason"], "consecutive_failures")
        self.assertEqual(mod.exit_code_for("done"), 0)
        self.assertEqual(mod.exit_code_for("limit"), 0)
        self.assertNotEqual(mod.exit_code_for("consecutive_failures"), 0)
        self.assertEqual(mod.exit_code_for("consecutive_failures"), 3)
        self.assertEqual(mod.exit_code_for("hourly_cap"), 4)
        self.assertEqual(mod.exit_code_for("daily_cap"), 5)
        self.assertEqual(mod.exit_code_for("state_error"), 6)
        self.assertEqual(mod.exit_code_for("interrupted"), 130)

    def test_serie_echecs_arrete_et_persiste(self):
        cands = self._cands(*[(f"https://x.com/u/status/{i}", T0 + i)
                              for i in range(1, 7)])
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            calls = []
            clock = FakeClock(T0)
            res = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=0, max_consecutive_failures=2,
                poster=lambda u, t, s: calls.append(u) or (False, "http 500"),
                clock=clock, sleep=clock.sleep, token="S",
                log_func=lambda m: None)
            self.assertEqual(len(calls), 2)
            self.assertEqual(res["failed"], 2)
            self.assertEqual(res["stop_reason"], "consecutive_failures")
            saved = json.loads(state_path.read_text())
            self.assertEqual(saved["consecutive_failures"], 2)
            self.assertEqual(saved["replayed"], [])
            # Au redémarrage avec la même série : arrêt immédiat, zéro POST.
            calls2 = []
            res2 = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=0, max_consecutive_failures=2,
                poster=lambda u, t, s: calls2.append(u) or (True, "202"),
                clock=FakeClock(T0 + 10), sleep=lambda s: None, token="S",
                log_func=lambda m: None)
            self.assertEqual(calls2, [])
            self.assertEqual(res2["stop_reason"], "consecutive_failures")

    def test_succes_reinitialise_la_serie(self):
        cands = self._cands(
            ("https://x.com/u/status/1", T0),
            ("https://x.com/u/status/2", T0 + 1),
            ("https://x.com/u/status/3", T0 + 2),
        )
        outcomes = [(False, "http 500"), (True, "202 queued"),
                    (False, "http 503")]
        calls = []
        st = mod.ReplayState()
        res = mod.run_replay(
            cands, state=st, delay=0, max_consecutive_failures=2,
            poster=lambda u, t, s: calls.append(u) or outcomes.pop(0),
            clock=FakeClock(T0), sleep=lambda s: None, token="S",
            log_func=lambda m: None)
        self.assertEqual(len(calls), 3)
        self.assertEqual(res["submitted"], 1)
        self.assertEqual(res["failed"], 2)
        self.assertEqual(st.consecutive_failures, 1)
        self.assertEqual(res["stop_reason"], "done")

    def test_jeton_jamais_affiche_ni_dans_etat(self):
        secret = "SUPER_SECRET_TOKEN_410"
        cands = self._cands(("https://x.com/u/status/1", T0))
        logs = []
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            clock = FakeClock(T0)
            with contextlib.redirect_stdout(out):
                mod.run_replay(
                    cands, state=mod.load_state(state_path),
                    state_path=state_path, delay=0, token=secret,
                    poster=lambda u, t, s: (False, "http 500"),
                    clock=clock, sleep=clock.sleep,
                    log_func=lambda m: logs.append(m))
            self.assertNotIn(secret, state_path.read_text())
        self.assertNotIn(secret, "\n".join(logs))
        self.assertNotIn(secret, out.getvalue())

    def test_keyboard_interrupt_sauvegarde_etat(self):
        cands = self._cands(
            ("https://x.com/u/status/1", T0),
            ("https://x.com/u/status/2", T0 + 1),
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            calls = []

            def poster(u, t, s):
                calls.append(u)
                if len(calls) == 2:
                    raise KeyboardInterrupt
                return True, "202 queued"

            res = mod.run_replay(
                cands, state=mod.load_state(state_path),
                state_path=state_path, delay=0, token="S", poster=poster,
                clock=FakeClock(T0), sleep=lambda s: None,
                log_func=lambda m: None)
            self.assertEqual(res["stop_reason"], "interrupted")
            saved = json.loads(state_path.read_text())
            self.assertEqual(saved["replayed"], ["https://x.com/u/status/1"])
            self.assertIn("last_run", saved)

    def test_no_state_n_ecrit_pas_de_fichier(self):
        cands = self._cands(("https://x.com/u/status/1", T0))
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            logf = Path(td) / "log"
            logf.write_text("2026-12-27 10:00:00 fetch https://x.com/u/status/1\n"
                            "2026-12-27 10:00:01 FAIL boom\n")
            tok = Path(td) / "tok"
            tok.write_text("S")
            out = io.StringIO()
            with mock.patch.object(mod, "post_url",
                                   return_value=(True, "202 queued")):
                with contextlib.redirect_stdout(out):
                    rc = mod.main(["--log", str(logf), "--seen",
                                   str(Path(td) / "none"), "--state",
                                   str(state_path), "--no-state", "--token-file",
                                   str(tok), "--delay", "0"])
            self.assertEqual(rc, 0)
            self.assertFalse(state_path.exists())


class PostUrlTest(unittest.TestCase):
    def test_post_202_entetes_et_sent_at(self):
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
            captured["data"] = req.data
            captured["timeout"] = timeout
            return FakeResponse(202, b"queued\n")

        with mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
            ok, detail = mod.post_url(
                "https://x.com/u/status/1", "TOKEN_X", "2026-12-26",
                hook="http://127.0.0.1:8765/hook")
        self.assertTrue(ok)
        self.assertIn("202", detail)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "http://127.0.0.1:8765/hook")
        self.assertEqual(captured["data"], b"https://x.com/u/status/1")
        self.assertEqual(captured["headers"]["x-token"], "TOKEN_X")
        self.assertEqual(captured["headers"]["x-sent-at"], "2026-12-26")
        self.assertEqual(captured["timeout"], 30)

    def test_post_200_sans_sent_at_invalide(self):
        def fake_urlopen(req, timeout=0):
            self.assertNotIn("X-sent-at", {k.lower() for k in req.headers})
            return FakeResponse(200, b"already have it\n")

        with mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
            ok, detail = mod.post_url("https://x.com/u/status/1", "T",
                                      "inconnu")
        self.assertTrue(ok)
        self.assertIn("already have it", detail)

    def test_post_http_500_et_erreur_reseau(self):
        err = urllib.error.HTTPError(
            "http://127.0.0.1:8765/hook", 500, "boom", {},
            io.BytesIO(b"internal"))
        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=err):
            ok, detail = mod.post_url("https://x.com/u/status/1", "SECRET")
        self.assertFalse(ok)
        self.assertIn("500", detail)
        self.assertNotIn("SECRET", detail)
        with mock.patch.object(mod.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("down")):
            ok2, detail2 = mod.post_url("https://x.com/u/status/1", "SECRET")
        self.assertFalse(ok2)
        self.assertIn("error", detail2)
        self.assertNotIn("SECRET", detail2)

    def test_jeton_depuis_env_si_fichier_absent(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MEMEDL_TOKEN": "ENVTOKEN"}):
                self.assertEqual(mod.read_token(str(Path(td) / "absent")),
                                 "ENVTOKEN")
            tok = Path(td) / "tok"
            tok.write_text("FILETOKEN\n")
            with mock.patch.dict(os.environ, {"MEMEDL_TOKEN": "ENVTOKEN"}):
                self.assertEqual(mod.read_token(str(tok)), "FILETOKEN")


class CliTest(unittest.TestCase):
    def test_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                mod.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        text = out.getvalue()
        for flag in ("--dry-run", "--delay", "--max-per-hour",
                     "--max-per-day", "--max-consecutive-failures",
                     "--ntfy-url", "--no-state", "--sites", "--order"):
            self.assertIn(flag, text)
        self.assertIn("Codes de sortie", text)

    def test_cli_replay_sur_fixture_synthetique(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text(LOG_FIXTURE)
            seenf = root / "seen.txt"
            seenf.write_text("")
            tok = root / "tok"
            tok.write_text("TOKEN_TEST\n")
            statef = root / "state.json"
            posted = []

            class Resp(FakeResponse):
                pass

            def fake_urlopen(req, timeout=0):
                posted.append(req.data.decode())
                return Resp(202, b"queued\n")

            out = io.StringIO()
            with mock.patch.object(mod.urllib.request, "urlopen", fake_urlopen):
                with contextlib.redirect_stdout(out):
                    rc = mod.main([
                        "--log", str(logf), "--seen", str(seenf),
                        "--state", str(statef), "--token-file", str(tok),
                        "--delay", "0", "--limit", "2", "--sites",
                        "instagram,x,reddit",
                    ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(posted), 2)
            # ordre newest par défaut : reddit puis x
            self.assertEqual(posted, [
                "https://www.reddit.com/r/x/comments/abc/",
                "https://x.com/user/status/111",
            ])
            self.assertNotIn("TOKEN_TEST", out.getvalue())
            self.assertNotIn("https://www.reddit.com", out.getvalue())
            self.assertTrue(statef.exists())
            saved = json.loads(statef.read_text())
            self.assertEqual(len(saved["replayed"]), 2)

    def test_cli_safety_stops_sortent_non_zero(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text("2026-12-27 10:00:00 fetch https://x.com/u/status/1\n"
                            "2026-12-27 10:00:01 FAIL boom\n")
            tok = root / "tok"
            tok.write_text("S")
            cases = [
                (["--max-consecutive-failures", "1"], 3, (False, "http 500")),
                (["--max-per-hour", "0"], 4, (True, "202 queued")),
                (["--max-per-day", "0"], 5, (True, "202 queued")),
            ]
            for extra, expected_rc, outcome in cases:
                statef = root / f"state-{expected_rc}.json"
                out = io.StringIO()
                with mock.patch.object(mod, "post_url", return_value=outcome), \
                        contextlib.redirect_stdout(out):
                    rc = mod.main([
                        "--log", str(logf), "--seen", str(root / "none"),
                        "--state", str(statef), "--token-file", str(tok),
                        "--delay", "0", "--sites", "all", *extra,
                    ])
                self.assertEqual(rc, expected_rc)
                self.assertNotEqual(rc, 0)

    def test_cli_echec_save_etat_abandonne_non_zero(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text("2026-12-27 10:00:00 fetch https://x.com/u/status/1\n"
                            "2026-12-27 10:00:01 FAIL boom\n")
            tok = root / "tok"
            tok.write_text("S")
            statef = root / "state.json"
            out = io.StringIO()
            with mock.patch.object(mod, "save_state",
                                   side_effect=OSError("disque plein")), \
                    mock.patch.object(mod, "post_url",
                                      side_effect=AssertionError("POST interdit")), \
                    contextlib.redirect_stdout(out):
                rc = mod.main([
                    "--log", str(logf), "--seen", str(root / "none"),
                    "--state", str(statef), "--token-file", str(tok),
                    "--delay", "0", "--sites", "all",
                ])
            self.assertEqual(rc, 6)
            self.assertIn("state save FAIL", out.getvalue())
            self.assertFalse(statef.exists())

    def test_cli_jeton_absent_refuse_sans_post(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logf = root / "memedl.log"
            logf.write_text(LOG_FIXTURE)
            statef = root / "state.json"
            out = io.StringIO()
            env = {k: v for k, v in os.environ.items() if k != "MEMEDL_TOKEN"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(mod.urllib.request, "urlopen",
                                      side_effect=AssertionError("POST interdit")):
                with contextlib.redirect_stdout(out):
                    rc = mod.main([
                        "--log", str(logf), "--seen", str(root / "none"),
                        "--state", str(statef), "--token-file",
                        str(root / "absent"), "--delay", "0",
                    ])
            self.assertEqual(rc, 2)
            self.assertIn("jeton", out.getvalue())
            self.assertFalse(statef.exists())


if __name__ == "__main__":
    unittest.main()
