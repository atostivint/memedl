"""Convert a pasted browser "Copy as cURL" command into a Netscape cookies.txt.

Stdlib only.  Cookie values are never included in logs, exception messages or
repr output; errors only mention reasons, counts and (when safe) cookie names.
"""
from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

MAX_INPUT_BYTES = 1024 * 1024
MAX_COOKIES = 500
DEFAULT_DOMAIN = ".instagram.com"
NETSCAPE_HEADER = "# Netscape HTTP Cookie File"

_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")

# curl options that consume the following argument when written without '='.
_ARG_LONG = {
    "--header", "--cookie", "--user-agent", "--url", "--referer", "--request",
    "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
    "--form", "--form-string", "--user", "--proxy", "--output", "--cookie-jar",
    "--connect-timeout", "--max-time", "--retry", "--retry-delay",
    "--retry-max-time", "--write-out", "--config", "--upload-file", "--cert",
    "--key", "--cacert", "--capath", "--resolve", "--connect-to", "--interface",
    "--limit-rate", "--max-filesize", "--range", "--dump-header", "--trace",
    "--trace-ascii", "--stderr", "--proxy-user", "--oauth2-bearer",
    "--aws-sigv4", "--variable", "--expand-url", "--expand-header",
    "--expand-data", "--json", "--url-query", "--proto", "--proto-redir",
    "--tls-max", "--ciphers", "--dns-servers", "--keepalive-time", "--local-port",
    "--noproxy", "--preproxy", "--socks4", "--socks4a", "--socks5",
    "--socks5-hostname", "--proxy-header", "--expect100-timeout",
    "--happy-eyeballs-timeout-ms", "--max-redirs", "--max-connects",
    "--speed-limit", "--speed-time", "--time-cond", "--unix-socket",
    "--abstract-unix-socket", "--netrc-file", "--output-dir",
    "--create-file-mode", "--mail-from", "--mail-rcpt", "--ftp-port", "--quote",
    "--telnet-option", "--krb", "--login-options", "--sasl-authzid",
    "--service-name", "--delegation", "--hostpubmd5", "--pubkey", "--crlfile",
    "--engine", "--egd-file", "--random-file", "--key-type", "--pass",
    "--cert-type",
    "--doh-url", "--continue-at", "--hsts", "--alt-svc", "--etag-save",
    "--etag-compare", "--proxy-cacert", "--proxy-cert", "--proxy-key",
    "--proxy-capath", "--tlsuser", "--tlspassword", "--tlsauthtype",
    "--proxy-tlsuser", "--proxy-tlspassword", "--proxy-tlsauthtype",
    "--proxy-cert-type", "--proxy-ciphers", "--proxy-crlfile",
    "--proxy-key-type", "--proxy-pass", "--proxy-pinnedpubkey",
    "--proxy-service-name", "--proxy-tls13-ciphers", "--dns-interface",
    "--dns-ipv4-addr", "--dns-ipv6-addr", "--ftp-account",
    "--ftp-alternative-to-user", "--ftp-method", "--mail-auth",
    "--pinnedpubkey", "--proto-default", "--request-target",
    "--tls13-ciphers", "--proxy1.0", "--trace-config", "--hostpubsha256",
    "--socks5-gssapi-service", "--vlan-priority", "--ip-tos",
}
_ARG_SHORT = set("HbAeXdFuxocmwKTEryzCDUQtP")


class CookieStoreError(ValueError):
    """Base error for cookies_store."""


class CookieParseError(CookieStoreError):
    """Input is not a usable curl command."""


class CookieInputTooLarge(CookieParseError):
    """Input exceeds MAX_INPUT_BYTES."""


class CookieDomainMismatch(CookieParseError):
    """Target URL host is outside the allowed domains."""


class NoCookiesFound(CookieParseError):
    """No usable cookie was found in the curl command."""


@dataclass
class Cookie:
    """One cookie entry.

    `value` is excluded from repr/str so debug output never leaks secrets.
    `http_only` is emitted as the Netscape `#HttpOnly_` prefix when true.
    Request `Cookie:` headers do not carry HttpOnly, so parsed cookies leave
    it false; callers that know better may set it before calling to_netscape().
    """

    name: str
    value: str = field(repr=False)
    domain: str = DEFAULT_DOMAIN
    path: str = "/"
    secure: bool = True
    include_subdomains: bool = True
    expires: int = 0
    http_only: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.domain, str) and self.domain.strip("."):
            self.domain = "." + self.domain.strip(".")


@dataclass
class ParsedCurl:
    """Result of parsing a curl command."""

    cookies: list[Cookie]
    domain: str
    urls: tuple[str, ...] = ()
    user_agent: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class WriteSummary:
    """Safe summary returned by write_curl_cookies (never contains values)."""

    path: Path
    cookie_count: int
    domain: str
    names: tuple[str, ...]
    user_agent_present: bool = False


def _display_name(name: object) -> str:
    if (
        isinstance(name, str)
        and name
        and len(name) <= 64
        and all(32 <= ord(ch) < 127 for ch in name)
    ):
        return repr(name)
    return "<invalid>"


def _decode_ansi_c(text: str, start: int) -> tuple[str, int]:
    """Decode bash $'...' starting at `start` (just after $')."""
    out: list[str] = []
    i = start
    n = len(text)
    simple = {
        "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
        "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\",
        "'": "'", '"': '"', "?": "?",
    }
    while i < n:
        ch = text[i]
        if ch == "'":
            return "".join(out), i + 1
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise CookieParseError("unterminated ANSI-C quoted string")
        esc = text[i]
        if esc in simple:
            out.append(simple[esc])
            i += 1
        elif esc == "x":
            i += 1
            j = i
            while j < n and j < i + 2 and text[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i:
                out.append("\\x")
            else:
                out.append(chr(int(text[i:j], 16)))
                i = j
        elif esc == "u":
            i += 1
            j = i
            while j < n and j < i + 4 and text[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i:
                out.append("\\u")
            else:
                out.append(chr(int(text[i:j], 16)))
                i = j
        elif esc == "U":
            i += 1
            j = i
            while j < n and j < i + 8 and text[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i:
                out.append("\\U")
            else:
                out.append(chr(int(text[i:j], 16)))
                i = j
        elif esc in "01234567":
            j = i
            while j < n and j < i + 3 and text[j] in "01234567":
                j += 1
            out.append(chr(int(text[i:j], 8)))
            i = j
        elif esc == "c" and i + 1 < n:
            out.append(chr(ord(text[i + 1].upper()) ^ 0x40))
            i += 2
        else:
            out.append("\\" + esc)
            i += 1
    raise CookieParseError("unterminated ANSI-C quoted string")


def _tokenize(text: str) -> list[str]:
    """Split a bash/cmd/PowerShell curl command into argv tokens."""
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    i = 0
    n = len(text)

    def flush() -> None:
        nonlocal in_token
        if in_token:
            tokens.append("".join(buf))
            buf.clear()
            in_token = False

    while i < n:
        ch = text[i]

        if ch in " \t\r\n":
            flush()
            i += 1
            continue

        # Line continuations outside quotes: bash \, PowerShell `, cmd ^.
        if ch in "\\`^" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue

        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            in_token = True
            decoded, i = _decode_ansi_c(text, i + 2)
            buf.append(decoded)
            continue

        if ch == "'":
            in_token = True
            i += 1
            while i < n and text[i] != "'":
                buf.append(text[i])
                i += 1
            if i >= n:
                raise CookieParseError("unterminated single-quoted string")
            i += 1
            continue

        if ch == '"':
            in_token = True
            i += 1
            while i < n and text[i] != '"':
                cur = text[i]
                if cur == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    if nxt in '"\\$`':
                        buf.append(nxt)
                        i += 2
                        continue
                    buf.append("\\")
                    i += 1
                    continue
                if cur == "`" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    if nxt in '"$`':
                        buf.append(nxt)
                        i += 2
                        continue
                buf.append(cur)
                i += 1
            if i >= n:
                raise CookieParseError("unterminated double-quoted string")
            i += 1
            continue

        # cmd.exe escaped quote: ^" opens a quoted segment closed by ^" or ".
        if ch == "^" and i + 1 < n and text[i + 1] == '"':
            in_token = True
            i += 2
            closed = False
            while i < n:
                if text[i] == "^" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == '"':
                        i += 2
                        closed = True
                        break
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    buf.append(nxt)
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    closed = True
                    break
                buf.append(text[i])
                i += 1
            if not closed:
                raise CookieParseError("unterminated quoted string")
            continue

        if ch == "\\" and i + 1 < n:
            buf.append(text[i + 1])
            in_token = True
            i += 2
            continue

        if ch == "^" and i + 1 < n:
            buf.append(text[i + 1])
            in_token = True
            i += 2
            continue

        if ch == "`" and i + 1 < n:
            buf.append(text[i + 1])
            in_token = True
            i += 2
            continue

        buf.append(ch)
        in_token = True
        i += 1

    flush()
    return tokens


def _normalize_domains(domains: str | Iterable[str]) -> list[str]:
    raw_list = [domains] if isinstance(domains, str) else list(domains)
    if not raw_list:
        raise ValueError("at least one allowed domain is required")
    result: list[str] = []
    for raw in raw_list:
        if not isinstance(raw, str):
            raise ValueError("allowed domain must be a string")
        value = raw.strip().lower()
        if "://" in value:
            try:
                host = urlsplit(value).hostname
            except ValueError:
                host = None
            if not host:
                raise ValueError("invalid allowed domain")
            value = host
        if ":" in value and value.count(":") == 1:
            value = value.split(":", 1)[0]
        value = value.strip(".")
        if value.startswith("www."):
            value = value[4:]
        if not value or not _DOMAIN_RE.match(value):
            raise ValueError("invalid allowed domain")
        if value not in result:
            result.append(value)
    return result


def _host_matches(host: str, base: str) -> bool:
    host = host.lower().rstrip(".")
    return host == base or host.endswith("." + base)


def _looks_like_url(token: str) -> bool:
    if "://" in token:
        return True
    if token.startswith("-") or "=" in token or ";" in token:
        return False
    if any(ch.isspace() for ch in token):
        return False
    first = token.split("/", 1)[0].split("?", 1)[0]
    return "." in first and not first.startswith(".")


def _extract_host(url: str) -> tuple[str, str]:
    value = url.strip()
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        raise CookieParseError("invalid target URL") from None
    if not host:
        raise CookieParseError("target URL has no host")
    return host.lower().rstrip("."), parts.scheme.lower()


def _parse_cookie_pairs(
    cookie_string: str, max_pairs: int | None = None
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in cookie_string.split(";"):
        part = raw.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if not name:
            continue
        if not _COOKIE_NAME_RE.match(name):
            raise CookieParseError("invalid cookie name in Cookie header")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise CookieParseError(
                f"cookie {_display_name(name)} contains an invalid control character"
            )
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise CookieParseError(
                f"cookie {_display_name(name)} contains an invalid surrogate"
            )
        if len(name) > 4096 or len(value) > 65536:
            raise CookieParseError(f"cookie {_display_name(name)} is too large")
        pairs.append((name, value))
        if max_pairs is not None and len(pairs) > max_pairs:
            raise CookieParseError(f"too many cookies (> {max_pairs})")
    return pairs


def _parse_header(value: str) -> tuple[str, str] | None:
    if ":" not in value:
        return None
    name, _, val = value.partition(":")
    return name.strip().lower(), val.strip()


def parse_curl_command(
    text: str,
    domains: str | Iterable[str] = DEFAULT_DOMAIN,
    *,
    secure: bool | None = None,
    max_cookies: int = MAX_COOKIES,
    allow_missing_url: bool = False,
) -> ParsedCurl:
    """Parse a curl command and return cookies plus safe metadata.

    `domains` may be a single domain or an iterable; leading dots and URL
    forms are accepted.  Target URLs must match one of the allowed domains.
    When no URL is present, parsing fails unless `allow_missing_url=True`,
    in which case the first allowed domain is used.
    """
    if not isinstance(text, str):
        raise CookieParseError("curl input must be a string")
    if max_cookies <= 0:
        raise ValueError("max_cookies must be positive")
    if len(text.encode("utf-8", "surrogatepass")) > MAX_INPUT_BYTES:
        raise CookieInputTooLarge(f"curl input exceeds {MAX_INPUT_BYTES} bytes")

    allowed = _normalize_domains(domains)
    tokens = _tokenize(text)
    if not tokens:
        raise CookieParseError("empty curl command")

    index = 0
    if tokens[0] == "&":
        index = 1
    if index >= len(tokens):
        raise CookieParseError("empty curl command")
    command = tokens[index].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if command.endswith(".exe"):
        command = command[:-4]
    if command != "curl":
        raise CookieParseError("input does not look like a curl command")
    index += 1

    cookie_strings: list[str] = []
    urls: list[str] = []
    user_agent: str | None = None
    end_of_options = False

    def handle_header(value: str) -> None:
        nonlocal user_agent
        parsed = _parse_header(value)
        if parsed is None:
            return
        name, val = parsed
        if name == "cookie":
            cookie_strings.append(val)
        elif name == "user-agent":
            user_agent = val

    def handle_cookie_option(value: str) -> None:
        # curl -b also accepts a filename; only strings with '=' are cookies.
        if "=" in value:
            cookie_strings.append(value)

    while index < len(tokens):
        token = tokens[index]
        index += 1

        if end_of_options:
            if _looks_like_url(token):
                urls.append(token)
            continue

        if token == "--":
            end_of_options = True
            continue

        if token.startswith("--"):
            name, eq, value = token.partition("=")
            if name == "--header":
                if not eq:
                    if index >= len(tokens):
                        raise CookieParseError("missing value for --header")
                    value = tokens[index]
                    index += 1
                handle_header(value)
            elif name == "--cookie":
                if not eq:
                    if index >= len(tokens):
                        raise CookieParseError("missing value for --cookie")
                    value = tokens[index]
                    index += 1
                handle_cookie_option(value)
            elif name == "--user-agent":
                if not eq:
                    if index >= len(tokens):
                        raise CookieParseError("missing value for --user-agent")
                    value = tokens[index]
                    index += 1
                user_agent = value
            elif name == "--url":
                if not eq:
                    if index >= len(tokens):
                        raise CookieParseError("missing value for --url")
                    value = tokens[index]
                    index += 1
                urls.append(value)
            elif name in _ARG_LONG:
                if not eq:
                    if index >= len(tokens):
                        raise CookieParseError(f"missing value for {name}")
                    index += 1
            continue

        if token.startswith("-") and len(token) > 1:
            chars = token[1:]
            pos = 0
            while pos < len(chars):
                opt = chars[pos]
                if opt in _ARG_SHORT:
                    value = chars[pos + 1:]
                    if value.startswith("="):
                        value = value[1:]
                    if not value:
                        if index >= len(tokens):
                            raise CookieParseError(f"missing value for -{opt}")
                        value = tokens[index]
                        index += 1
                    if opt == "H":
                        handle_header(value)
                    elif opt == "b":
                        handle_cookie_option(value)
                    elif opt == "A":
                        user_agent = value
                    break
                pos += 1
            continue

        if _looks_like_url(token):
            urls.append(token)

    matched_bases: list[str] = []
    first_scheme: str | None = None
    for raw_url in urls:
        host, scheme = _extract_host(raw_url)
        if first_scheme is None:
            first_scheme = scheme
        match = next((base for base in allowed if _host_matches(host, base)), None)
        if match is None:
            raise CookieDomainMismatch(
                f"target host {host!r} is not allowed "
                f"(allowed: {', '.join(allowed)})"
            )
        matched_bases.append(match)

    if not urls and not allow_missing_url:
        raise CookieParseError(
            "curl command has no target URL; pass allow_missing_url=True "
            "to bind cookies to the requested domain"
        )

    if not cookie_strings:
        raise NoCookiesFound(
            "no Cookie header or -b/--cookie option found in curl command"
        )

    pairs: list[tuple[str, str]] = []
    for cookie_string in cookie_strings:
        pairs.extend(_parse_cookie_pairs(cookie_string, max_cookies))
    if not pairs:
        raise NoCookiesFound("no usable cookie found in curl command")
    if len(pairs) > max_cookies:
        raise CookieParseError(
            f"too many cookies ({len(pairs)} > {max_cookies})"
        )

    deduped: dict[str, str] = {}
    for name, value in pairs:
        deduped[name] = value  # last occurrence wins

    base = matched_bases[0] if matched_bases else allowed[0]
    domain = "." + base
    if secure is None:
        secure_flag = first_scheme != "http"
    else:
        secure_flag = bool(secure)

    cookies = [
        Cookie(
            name=name,
            value=value,
            domain=domain,
            path="/",
            secure=secure_flag,
            include_subdomains=True,
            expires=0,
            http_only=False,
        )
        for name, value in deduped.items()
    ]
    return ParsedCurl(
        cookies=cookies,
        domain=domain,
        urls=tuple(urls),
        user_agent=user_agent,
    )


def parse_curl(
    text: str,
    domains: str | Iterable[str] = DEFAULT_DOMAIN,
    *,
    secure: bool | None = None,
    max_cookies: int = MAX_COOKIES,
    allow_missing_url: bool = False,
) -> list[Cookie]:
    """Parse a curl command and return the usable cookies.

    URL-less commands are rejected unless `allow_missing_url=True`.
    """
    return parse_curl_command(
        text,
        domains=domains,
        secure=secure,
        max_cookies=max_cookies,
        allow_missing_url=allow_missing_url,
    ).cookies


def _validate_cookie_for_output(cookie: Cookie) -> None:
    if not isinstance(cookie, Cookie):
        raise TypeError("cookies must be Cookie instances")
    for field_name in ("domain", "path", "name", "value"):
        value = getattr(cookie, field_name)
        if not isinstance(value, str) or any(
            ch in "\t\r\n\0" or 0xD800 <= ord(ch) <= 0xDFFF for ch in value
        ):
            raise CookieStoreError(
                f"cookie {_display_name(cookie.name)} has an invalid "
                f"{field_name} for Netscape output"
            )
    if not cookie.domain or not cookie.name:
        raise CookieStoreError(
            f"cookie {_display_name(cookie.name)} is missing domain or name"
        )
    if not isinstance(cookie.expires, int) or cookie.expires < 0:
        raise CookieStoreError(
            f"cookie {_display_name(cookie.name)} has an invalid expires value"
        )


def to_netscape(cookies: Iterable[Cookie], *, header: bool = True) -> str:
    """Render cookies as Netscape cookies.txt text (7 tab-separated columns)."""
    lines: list[str] = []
    if header:
        lines.append(NETSCAPE_HEADER)
        lines.append("# Generated by cookies_store.py")
    for cookie in cookies:
        _validate_cookie_for_output(cookie)
        prefix = "#HttpOnly_" if cookie.http_only else ""
        include = "TRUE" if cookie.include_subdomains else "FALSE"
        secure = "TRUE" if cookie.secure else "FALSE"
        lines.append(
            f"{prefix}{cookie.domain}\t{include}\t{cookie.path}\t{secure}\t"
            f"{cookie.expires}\t{cookie.name}\t{cookie.value}"
        )
    return "\n".join(lines) + "\n"


def write_curl_cookies(
    text: str,
    path: str | os.PathLike[str],
    domains: str | Iterable[str] = DEFAULT_DOMAIN,
    *,
    secure: bool | None = None,
    max_cookies: int = MAX_COOKIES,
    allow_missing_url: bool = False,
) -> WriteSummary:
    """Parse a curl command and atomically write a Netscape cookies.txt.

    Parsing and validation happen before any filesystem change, so an invalid
    command never overwrites an existing destination.  URL-less commands are
    rejected unless `allow_missing_url=True`.  The temp file is created in the
    destination directory and moved with os.replace(); mode 0600 is set
    best-effort (POSIX; ignored if the platform refuses).
    """
    parsed = parse_curl_command(
        text,
        domains=domains,
        secure=secure,
        max_cookies=max_cookies,
        allow_missing_url=allow_missing_url,
    )
    if not parsed.cookies:
        raise NoCookiesFound("no usable cookie found in curl command")
    content = to_netscape(parsed.cookies)

    destination = Path(path)
    parent = destination.parent if str(destination.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)

    fd: int | None = None
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=str(parent)
        )
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(content.encode("utf-8"))
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, destination)
        tmp_name = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    return WriteSummary(
        path=destination,
        cookie_count=len(parsed.cookies),
        domain=parsed.domain,
        names=tuple(cookie.name for cookie in parsed.cookies),
        user_agent_present=parsed.user_agent is not None,
    )
