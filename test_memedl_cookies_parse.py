"""Tests for cookies_store: parse Copy as cURL into Netscape cookies.txt."""
import os
import pathlib
import stat
import tempfile
import unittest
from unittest import mock

import cookies_store
from cookies_store import (
    Cookie,
    CookieDomainMismatch,
    CookieInputTooLarge,
    CookieParseError,
    CookieStoreError,
    NoCookiesFound,
    parse_curl,
    parse_curl_command,
    to_netscape,
    write_curl_cookies,
)

FAKE_SESSION = "FAKE_SESSION_VALUE_123"
FAKE_CSRF = "FAKE_CSRF_VALUE=="
FAKE_MID = "FAKE_MID=with=equals"


class BashCurlTest(unittest.TestCase):
    def test_bash_single_quotes_and_continuations(self):
        text = r"""curl 'https://www.instagram.com/api/v1/feed/' \
  -H 'accept: */*' \
  -H 'CoOkIe: sessionid=FAKE_SESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE==; mid=FAKE_MID=with=equals' \
  -H 'user-agent: FakeAgent/1.0' \
  --compressed"""
        parsed = parse_curl_command(text)
        self.assertEqual(parsed.domain, ".instagram.com")
        self.assertEqual(parsed.user_agent, "FakeAgent/1.0")
        self.assertEqual(parsed.urls, ("https://www.instagram.com/api/v1/feed/",))
        cookies = {c.name: c for c in parsed.cookies}
        self.assertEqual(set(cookies), {"sessionid", "csrftoken", "mid"})
        self.assertEqual(cookies["sessionid"].value, FAKE_SESSION)
        self.assertEqual(cookies["csrftoken"].value, FAKE_CSRF)
        self.assertEqual(cookies["mid"].value, FAKE_MID)
        for c in parsed.cookies:
            self.assertEqual(c.domain, ".instagram.com")
            self.assertEqual(c.path, "/")
            self.assertTrue(c.secure)
            self.assertTrue(c.include_subdomains)
            self.assertEqual(c.expires, 0)
            self.assertFalse(c.http_only)

    def test_bash_double_quotes(self):
        text = 'curl "https://www.instagram.com/" -H "cookie: sessionid=FAKE_SESSION_VALUE_123"'
        cookies = parse_curl(text)
        self.assertEqual(len(cookies), 1)
        self.assertEqual(cookies[0].name, "sessionid")
        self.assertEqual(cookies[0].value, FAKE_SESSION)

    def test_bash_ansi_c_quoting(self):
        text = r"""curl $'https://www.instagram.com/api/v1/feed/' \
  -H $'cookie: sessionid=FAKE\x5fSESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE\u003d\u003d'"""
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies["sessionid"], FAKE_SESSION)
        self.assertEqual(cookies["csrftoken"], FAKE_CSRF)


class CmdCurlTest(unittest.TestCase):
    def test_cmd_caret_quotes_and_continuations(self):
        text = r"""curl ^"https://www.instagram.com/api/v1/feed/^" ^
  -H ^"accept: */*^" ^
  -H ^"cookie: sessionid=FAKE_SESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE==^" ^
  -b ^"mid=FAKE_MID=with=equals^" ^
  --compressed"""
        parsed = parse_curl_command(text)
        self.assertEqual(parsed.domain, ".instagram.com")
        self.assertEqual(parsed.urls, ("https://www.instagram.com/api/v1/feed/",))
        cookies = {c.name: c.value for c in parsed.cookies}
        self.assertEqual(cookies, {
            "sessionid": FAKE_SESSION,
            "csrftoken": FAKE_CSRF,
            "mid": FAKE_MID,
        })


    def test_cmd_escaped_ampersand_in_url(self):
        text = r"""curl ^"https://www.instagram.com/api?x=1^&y=2^" ^
  -H ^"cookie: a=b^" """
        parsed = parse_curl_command(text)
        self.assertEqual(parsed.urls, ("https://www.instagram.com/api?x=1&y=2",))


class PowerShellCurlTest(unittest.TestCase):
    def test_powershell_backtick_continuations(self):
        text = r"""curl.exe "https://www.instagram.com/api/v1/feed/" `
  -H "accept: */*" `
  -H "cookie: sessionid=FAKE_SESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE==" `
  -b "mid=FAKE_MID=with=equals" """
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies, {
            "sessionid": FAKE_SESSION,
            "csrftoken": FAKE_CSRF,
            "mid": FAKE_MID,
        })

    def test_powershell_single_quotes(self):
        text = "curl.exe 'https://www.instagram.com/' -H 'cookie: sessionid=FAKE_SESSION_VALUE_123'"
        cookies = parse_curl(text)
        self.assertEqual(cookies[0].value, FAKE_SESSION)


class CookieSourcesTest(unittest.TestCase):
    def test_multiple_headers_and_cookie_options(self):
        text = (
            "curl 'https://www.instagram.com/' "
            "-H 'cookie: a=1; b=2' "
            "-H 'Cookie: c=3' "
            "--cookie 'd=4; e=5' "
            "-b 'f=6' "
            "--cookie='g=7' "
            "-H'cookie: h=8' "
            "-b'i=9'"
        )
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies, {
            "a": "1", "b": "2", "c": "3", "d": "4", "e": "5",
            "f": "6", "g": "7", "h": "8", "i": "9",
        })

    def test_header_equals_and_attached_forms(self):
        text = (
            "curl 'https://www.instagram.com/' "
            "--header='cookie: a=1' "
            "--cookie=b=2 "
            "-H'cookie: c=3' "
            "-b'd=4'"
        )
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies, {"a": "1", "b": "2", "c": "3", "d": "4"})

    def test_value_with_equals_preserved(self):
        text = "curl 'https://www.instagram.com/' -H 'cookie: token=a=b=c==; plain=x'"
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies["token"], "a=b=c==")
        self.assertEqual(cookies["plain"], "x")

    def test_duplicate_names_last_wins(self):
        text = "curl 'https://www.instagram.com/' -H 'cookie: dup=first; keep=1' -b 'dup=second'"
        cookies = {c.name: c.value for c in parse_curl(text)}
        self.assertEqual(cookies, {"dup": "second", "keep": "1"})

    def test_cookie_option_without_equals_is_ignored(self):
        text = "curl 'https://www.instagram.com/' -b /tmp/some-cookies.txt -H 'cookie: a=1'"
        cookies = parse_curl(text)
        self.assertEqual([(c.name, c.value) for c in cookies], [("a", "1")])

    def test_boolean_flags_do_not_consume_url(self):
        cookies = parse_curl(
            "curl --retry-all-errors --compressed -L "
            "'https://www.instagram.com/' -H 'cookie: a=b'"
        )
        self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_doh_url_value_not_treated_as_target_url(self):
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' "
            "--doh-url 'https://dns.google/dns-query' "
            "-H 'cookie: a=b'"
        )
        self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_proxy1_0_value_not_treated_as_target_url(self):
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' "
            "--proxy1.0 http://proxy.corp.example:8080 "
            "-H 'cookie: a=b'"
        )
        self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_argument_taking_long_options_do_not_become_urls(self):
        options = (
            "--doh-url", "--continue-at", "--hsts", "--alt-svc",
            "--etag-save", "--etag-compare", "--proxy-cacert", "--proxy-cert",
            "--proxy-key", "--proxy-capath", "--tlsuser", "--tlspassword",
            "--tlsauthtype", "--proxy-tlsuser", "--proxy-tlspassword",
            "--proxy1.0", "--trace-config", "--hostpubsha256",
            "--socks5-gssapi-service", "--vlan-priority", "--ip-tos",
        )
        for option in options:
            with self.subTest(option=option):
                cookies = parse_curl(
                    f"curl 'https://www.instagram.com/' {option} "
                    "'https://example.invalid/value' -H 'cookie: a=b'"
                )
                self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_user_agent_captured(self):
        parsed = parse_curl_command(
            "curl 'https://www.instagram.com/' -A 'FakeUA/2.0' -H 'cookie: a=b'"
        )
        self.assertEqual(parsed.user_agent, "FakeUA/2.0")
        parsed = parse_curl_command(
            "curl 'https://www.instagram.com/' --user-agent 'FakeUA/3.0' -H 'cookie: a=b'"
        )
        self.assertEqual(parsed.user_agent, "FakeUA/3.0")


class DomainFilteringTest(unittest.TestCase):
    def test_default_domain_accepts_www_and_bare_host(self):
        for url in (
            "https://www.instagram.com/p/x",
            "https://instagram.com/p/x",
            "https://m.instagram.com/p/x",
        ):
            cookies = parse_curl(f"curl '{url}' -H 'cookie: a=b'")
            self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_default_domain_rejects_other_sites(self):
        for url in (
            "https://www.reddit.com/r/test",
            "https://evilinstagram.com/",
            "https://instagram.com.evil.com/",
        ):
            with self.assertRaises(CookieDomainMismatch) as ctx:
                parse_curl(f"curl '{url}' -H 'cookie: sessionid=SECRET_VALUE'")
            self.assertNotIn("SECRET_VALUE", str(ctx.exception))

    def test_configurable_domain_reddit(self):
        cookies = parse_curl(
            "curl 'https://old.reddit.com/r/test' -H 'cookie: reddit_session=FAKE'",
            domains=".reddit.com",
        )
        self.assertEqual(cookies[0].domain, ".reddit.com")
        self.assertEqual(cookies[0].name, "reddit_session")

    def test_configurable_domain_without_leading_dot_and_url_form(self):
        for domain in ("reddit.com", ".reddit.com", "https://www.reddit.com/"):
            cookies = parse_curl(
                "curl 'https://www.reddit.com/' -H 'cookie: a=b'",
                domains=domain,
            )
            self.assertEqual(cookies[0].domain, ".reddit.com")

    def test_domain_list_selects_matching_domain(self):
        domains = (".instagram.com", ".reddit.com")
        cookies = parse_curl(
            "curl 'https://www.reddit.com/' -H 'cookie: a=b'", domains=domains
        )
        self.assertEqual(cookies[0].domain, ".reddit.com")
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' -H 'cookie: a=b'", domains=domains
        )
        self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_no_url_rejected_by_default(self):
        with self.assertRaises(CookieParseError) as ctx:
            parse_curl("curl -H 'cookie: sessionid=SECRET_VALUE'")
        self.assertNotIn("SECRET_VALUE", str(ctx.exception))

    def test_no_url_uses_requested_domain_with_opt_in(self):
        cookies = parse_curl("curl -H 'cookie: a=b'", allow_missing_url=True)
        self.assertEqual(cookies[0].domain, ".instagram.com")
        cookies = parse_curl(
            "curl -H 'cookie: a=b'", domains=".reddit.com", allow_missing_url=True
        )
        self.assertEqual(cookies[0].domain, ".reddit.com")

    def test_url_option_is_checked(self):
        cookies = parse_curl(
            "curl --url 'https://www.instagram.com/' -H 'cookie: a=b'"
        )
        self.assertEqual(cookies[0].domain, ".instagram.com")
        with self.assertRaises(CookieDomainMismatch):
            parse_curl(
                "curl --url 'https://www.reddit.com/' -H 'cookie: a=b'"
            )

    def test_invalid_domain_configuration(self):
        with self.assertRaises(ValueError):
            parse_curl("curl -H 'cookie: a=b'", domains=())
        with self.assertRaises(ValueError):
            parse_curl("curl -H 'cookie: a=b'", domains="bad domain")


class NetscapeFormatTest(unittest.TestCase):
    def test_to_netscape_columns_and_header(self):
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' "
            "-H 'cookie: sessionid=FAKE_SESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE=='"
        )
        text = to_netscape(cookies)
        lines = text.splitlines()
        self.assertEqual(lines[0], "# Netscape HTTP Cookie File")
        cookie_lines = lines[2:]
        self.assertEqual(len(cookie_lines), 2)
        for line in cookie_lines:
            cols = line.split("\t")
            self.assertEqual(len(cols), 7)
            self.assertEqual(cols[0], ".instagram.com")
            self.assertEqual(cols[1], "TRUE")
            self.assertEqual(cols[2], "/")
            self.assertEqual(cols[3], "TRUE")
            self.assertEqual(cols[4], "0")
        self.assertEqual(cookie_lines[0].split("\t")[5:], ["sessionid", FAKE_SESSION])
        self.assertEqual(cookie_lines[1].split("\t")[5:], ["csrftoken", FAKE_CSRF])

    def test_secure_false_and_http_url(self):
        cookies = parse_curl("curl 'http://www.instagram.com/' -H 'cookie: a=b'")
        self.assertFalse(cookies[0].secure)
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' -H 'cookie: a=b'", secure=False
        )
        self.assertFalse(cookies[0].secure)
        cookies = parse_curl(
            "curl 'https://www.instagram.com/' -H 'cookie: a=b'", secure=True
        )
        self.assertTrue(cookies[0].secure)

    def test_httponly_prefix_emitted(self):
        cookie = Cookie(
            name="sessionid", value="FAKE", domain=".instagram.com", http_only=True
        )
        lines = to_netscape([cookie]).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[2].startswith("#HttpOnly_.instagram.com\t"))
        cols = lines[2].split("\t")
        self.assertEqual(len(cols), 7)
        self.assertEqual(cols[0], "#HttpOnly_.instagram.com")
        self.assertEqual(cols[5:], ["sessionid", "FAKE"])

    def test_to_netscape_rejects_tab_in_value(self):
        cookie = Cookie(name="a", value="bad\tvalue")
        with self.assertRaises(CookieStoreError) as ctx:
            to_netscape([cookie])
        self.assertNotIn("bad", str(ctx.exception))


class SurrogateTest(unittest.TestCase):
    def test_ansi_c_escaped_surrogate_rejected(self):
        text = r"curl 'https://www.instagram.com/' -H $'cookie: sessionid=FAKE\ud800VALUE'"
        with self.assertRaises(CookieParseError) as ctx:
            parse_curl(text)
        self.assertNotIn("FAKE", str(ctx.exception))

    def test_literal_surrogate_in_input_rejected(self):
        text = "curl 'https://www.instagram.com/' -H 'cookie: sessionid=FAKE\ud800VALUE'"
        with self.assertRaises(CookieParseError) as ctx:
            parse_curl(text)
        self.assertNotIn("FAKE", str(ctx.exception))

    def test_literal_surrogate_in_url_does_not_crash(self):
        text = "curl 'https://www.instagram.com/\ud800' -H 'cookie: a=b'"
        cookies = parse_curl(text)
        self.assertEqual(cookies[0].domain, ".instagram.com")

    def test_to_netscape_rejects_surrogate_value(self):
        cookie = Cookie(name="a", value="FAKE\ud800VALUE")
        with self.assertRaises(CookieStoreError) as ctx:
            to_netscape([cookie])
        self.assertNotIn("FAKE", str(ctx.exception))


class WriteAndErrorsTest(unittest.TestCase):
    def test_write_atomic_and_mode(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            text = (
                "curl 'https://www.instagram.com/' "
                "-H 'cookie: sessionid=FAKE_SESSION_VALUE_123; csrftoken=FAKE_CSRF_VALUE=='"
            )
            summary = write_curl_cookies(text, dest)
            self.assertEqual(summary.cookie_count, 2)
            self.assertEqual(summary.domain, ".instagram.com")
            self.assertEqual(summary.names, ("sessionid", "csrftoken"))
            self.assertFalse(summary.user_agent_present)
            content = dest.read_text(encoding="utf-8")
            lines = content.splitlines()
            self.assertEqual(lines[0], "# Netscape HTTP Cookie File")
            self.assertEqual(len(lines[2:]), 2)
            self.assertEqual(list(pathlib.Path(td).iterdir()), [dest])
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    def test_write_no_url_requires_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            dest.write_text("SENTINEL\n", encoding="utf-8")
            with self.assertRaises(CookieParseError):
                write_curl_cookies("curl -H 'cookie: a=b'", dest)
            self.assertEqual(dest.read_text(encoding="utf-8"), "SENTINEL\n")
            summary = write_curl_cookies(
                "curl -H 'cookie: a=b'", dest, allow_missing_url=True
            )
            self.assertEqual(summary.cookie_count, 1)
            self.assertIn("\ta\tb", dest.read_text(encoding="utf-8"))

    def test_write_replaces_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            dest.write_text("OLD\n", encoding="utf-8")
            write_curl_cookies(
                "curl 'https://www.instagram.com/' -H 'cookie: a=b'", dest
            )
            self.assertNotIn("OLD", dest.read_text(encoding="utf-8"))
            self.assertIn("\ta\tb", dest.read_text(encoding="utf-8"))

    def test_no_cookie_rejected_and_existing_file_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            dest.write_text("SENTINEL\n", encoding="utf-8")
            bad_inputs = [
                "",
                "   ",
                "curl 'https://www.instagram.com/'",
                "curl -H 'accept: */*' 'https://www.instagram.com/'",
                "not a curl command",
                "curl 'https://www.instagram.com/' -H 'cookie: malformed'",
            ]
            for bad in bad_inputs:
                with self.assertRaises(CookieParseError):
                    write_curl_cookies(bad, dest)
                self.assertEqual(dest.read_text(encoding="utf-8"), "SENTINEL\n")

    def test_domain_mismatch_leaves_existing_file_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            dest.write_text("SENTINEL\n", encoding="utf-8")
            with self.assertRaises(CookieDomainMismatch):
                write_curl_cookies(
                    "curl 'https://www.reddit.com/' -H 'cookie: a=b'", dest
                )
            self.assertEqual(dest.read_text(encoding="utf-8"), "SENTINEL\n")

    def test_atomic_replace_failure_keeps_destination_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "cookies.txt"
            dest.write_text("OLD\n", encoding="utf-8")
            with mock.patch(
                "cookies_store.os.replace", side_effect=OSError("replace failed")
            ):
                with self.assertRaises(OSError):
                    write_curl_cookies(
                        "curl 'https://www.instagram.com/' -H 'cookie: a=b'", dest
                    )
            self.assertEqual(dest.read_text(encoding="utf-8"), "OLD\n")
            self.assertEqual(
                [p.name for p in pathlib.Path(td).iterdir()], ["cookies.txt"]
            )

    def test_input_size_limit(self):
        huge = "curl " + "a" * (cookies_store.MAX_INPUT_BYTES + 1)
        with self.assertRaises(CookieInputTooLarge) as ctx:
            parse_curl(huge)
        self.assertNotIn("aaaa", str(ctx.exception))

    def test_absurd_cookie_count_rejected(self):
        pairs = "; ".join(f"c{i}=v{i}" for i in range(5))
        with self.assertRaises(CookieParseError) as ctx:
            parse_curl(
                f"curl 'https://www.instagram.com/' -H 'cookie: {pairs}'",
                max_cookies=3,
            )
        self.assertNotIn("v0", str(ctx.exception))

    def test_unterminated_quote_rejected(self):
        with self.assertRaises(CookieParseError):
            parse_curl("curl 'https://www.instagram.com/ -H 'cookie: a=b'")

    def test_no_cookie_value_in_repr_or_errors(self):
        secret = "SUPER_SECRET_COOKIE_VALUE_XYZ"
        cookie = Cookie(name="sessionid", value=secret)
        self.assertNotIn(secret, repr(cookie))
        self.assertNotIn(secret, str(cookie))

        parsed = parse_curl_command(
            f"curl 'https://www.instagram.com/' -H 'cookie: sessionid={secret}'"
        )
        self.assertNotIn(secret, repr(parsed))
        self.assertNotIn(secret, str(parsed))

        with self.assertRaises(CookieParseError) as ctx:
            parse_curl(
                f"curl 'https://www.instagram.com/' -H 'cookie: sessionid={secret}\x01'"
            )
        self.assertNotIn(secret, str(ctx.exception))

        with self.assertRaises(CookieDomainMismatch) as ctx:
            parse_curl(
                f"curl 'https://www.reddit.com/' -H 'cookie: sessionid={secret}'"
            )
        self.assertNotIn(secret, str(ctx.exception))

        bad = Cookie(name="sessionid", value=secret + "\n")
        with self.assertRaises(CookieStoreError) as ctx:
            to_netscape([bad])
        self.assertNotIn(secret, str(ctx.exception))

        with tempfile.TemporaryDirectory() as td:
            summary = write_curl_cookies(
                f"curl 'https://www.instagram.com/' -H 'cookie: sessionid={secret}'",
                pathlib.Path(td) / "cookies.txt",
            )
            self.assertNotIn(secret, repr(summary))
            self.assertNotIn(secret, str(summary))


if __name__ == "__main__":
    unittest.main()
