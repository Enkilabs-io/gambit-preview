"""
Outbound request guard and safe template rendering helpers.

Every HTTP request Gambit makes goes through a session from
`guarded_session()`. Its adapter checks each hop, including every redirect,
and refuses hosts that resolve to loopback, private, link-local, reserved or
multicast addresses. Each new connection resolves the name once, refuses
it if any address is non-public, and then dials that validated address
directly, so a DNS answer that changes between the check and the connect
(DNS rebinding) never reaches a private address. That keeps a watched site (or a typo in the watchlist)
from steering the scanner at your own network or a cloud metadata endpoint.

Set GAMBIT_ALLOW_PRIVATE_NETWORKS=1 only if you deliberately scan internal
hosts. Even then, cloud metadata and link-local addresses (169.254.0.0/16,
fe80::/10, fd00:ec2::/32 and the other known metadata endpoints, including
their NAT64 forms under 64:ff9b::/96 and 64:ff9b:1::/48) are refused, on every hop and on the connected peer.
"""
from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import socket
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool


# Per-host politeness throttle, applied to every request from every guarded
# session (audit, hiring and page monitoring alike), across threads.
POLITENESS_DELAY = 0.75  # min seconds between any two requests to the same host
_last_request_at: dict[str, float] = {}
_politeness_lock = threading.Lock()


def _polite_wait(host: str) -> None:
    """Block until POLITENESS_DELAY has passed since the last request to
    `host`, then claim the slot. Sleeps outside the lock."""
    while True:
        with _politeness_lock:
            now = time.monotonic()
            wait = POLITENESS_DELAY - (now - _last_request_at.get(host, 0.0))
            if wait <= 0:
                _last_request_at[host] = now
                return
        time.sleep(min(wait, POLITENESS_DELAY))


class BlockedHost(requests.exceptions.InvalidURL):
    """Raised for policy blocks that are not a DNS or transport failure."""


class BlockedNonPublicHost(BlockedHost):
    """Raised when a name resolved and any answer is private or reserved."""


def _private_allowed() -> bool:
    return os.environ.get("GAMBIT_ALLOW_PRIVATE_NETWORKS", "").strip().lower() in ("1", "true", "yes", "on")


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Local-use NAT64 prefix (RFC 8215). An operator may use any RFC 6052 prefix
# length inside it, so every layout that fits is decoded.
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def _nat64_local_candidates(ip: ipaddress.IPv6Address) -> tuple:
    """Every IPv4 address an address in 64:ff9b:1::/48 could carry under the
    RFC 6052 layouts for /48, /56, /64 and /96 prefixes. Bits 64 to 71 (the
    u-octet) are never part of the IPv4 address."""
    b = ip.packed
    return tuple(ipaddress.IPv4Address(x) for x in (
        b[6:8] + b[9:11],   # /48: bits 48-63 and 72-87
        b[7:8] + b[9:12],   # /56: bits 56-63 and 72-95
        b[9:13],            # /64: bits 72-103
        b[12:16],           # /96: bits 96-127
    ))

# Cloud metadata and link-local addresses are refused even with
# GAMBIT_ALLOW_PRIVATE_NETWORKS=1: that switch is for internal sites, and
# nothing a watched site can redirect to should ever reach an instance's
# credential endpoint.
_ALWAYS_BLOCKED_V4 = tuple(ipaddress.ip_network(n) for n in (
    "169.254.0.0/16",      # link-local, including AWS/GCP/Azure metadata 169.254.169.254
    "100.100.100.200/32",  # Alibaba Cloud metadata
    "168.63.129.16/32",    # Azure platform endpoint
    "192.0.0.192/32",      # Oracle Cloud metadata
))
_ALWAYS_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in (
    "fe80::/10",           # link-local
    "fd00:ec2::/32",       # AWS IPv6 metadata (fd00:ec2::254)
))


def _unwrap(ip):
    """The IPv4 address wrapped inside an IPv6 form (mapped, NAT64, 6to4),
    or the address itself. Local-use NAT64 (64:ff9b:1::/48) is handled by
    _always_blocked, since its layout depends on the prefix length."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.sixtofour:
            return ip.sixtofour
    return ip


def _always_blocked(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64_LOCAL:
        return any(any(c in n for n in _ALWAYS_BLOCKED_V4) for c in _nat64_local_candidates(ip))
    ip = _unwrap(ip)
    nets = _ALWAYS_BLOCKED_V4 if isinstance(ip, ipaddress.IPv4Address) else _ALWAYS_BLOCKED_V6
    return any(ip in n for n in nets)


def _addr_blocked(addr: str) -> bool:
    try:
        return _always_blocked(ipaddress.ip_address(str(addr).split("%", 1)[0]))
    except ValueError:
        return False
# Shared address space (carrier-grade NAT). Some clouds put metadata services
# here (for example 100.100.100.200), so it is refused explicitly rather than
# relying on how a given Python version classifies it.
_SHARED_V4 = ipaddress.ip_network("100.64.0.0/10")


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        # Addresses that wrap an IPv4 address are judged by that address, so
        # a NAT64 or 6to4 form of a private range is refused too.
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _NAT64_LOCAL:
            return False  # local-use NAT64 only reaches a local translator (RFC 8215)
        elif ip.sixtofour:
            ip = ip.sixtofour
        elif ip.teredo:
            return False  # tunnelled; the real endpoint cannot be checked
    if isinstance(ip, ipaddress.IPv4Address) and ip in _SHARED_V4:
        return False
    return ip.is_global and not ip.is_multicast


def ascii_host(host: str | None) -> str:
    """A host name in its ASCII (punycode) form, lower-cased, or "" when it
    cannot be encoded. An internationalized name such as münchen.de becomes
    xn--mnchen-3ya.de, so it passes the same host checks as any other name."""
    host = (host or "").strip().lower()
    if not host or host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return ""


def _host_resolution_unusable(host: str | None) -> str | None:
    """None if the host may be fetched; else 'dns', 'reserved' or 'empty'."""
    host = (host or "").strip().strip("[]").lower()
    if _private_allowed():
        if not host:
            return "empty"
        try:
            if _always_blocked(ipaddress.ip_address(host)):
                return "reserved"
            return None
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(host, None)
        except (socket.gaierror, UnicodeError, OSError):
            return "dns"
        if any(_addr_blocked(info[4][0]) for info in infos):
            return "reserved"
        return None
    if not host:
        return "empty"
    try:
        if _ip_is_public(ipaddress.ip_address(host)):
            return None
        return "reserved"
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "reserved"
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return "dns"
    addrs = {info[4][0] for info in infos}
    if not addrs:
        return "dns"
    for a in addrs:
        try:
            if not _ip_is_public(ipaddress.ip_address(a.split("%", 1)[0])):
                return "reserved"
        except ValueError:
            return "reserved"
    return None


def host_is_public(host: str | None) -> bool:
    """True only if every address `host` resolves to is a public address."""
    issue = _host_resolution_unusable(host)
    if issue is None:
        return True
    if issue == "dns" and _private_allowed():
        return True  # the connection itself will fail
    return False


def assert_host_public_for_fetch(host: str | None) -> None:
    """Refuse non-public resolved addresses; DNS failures are transport errors."""
    issue = _host_resolution_unusable(host)
    if issue is None:
        return
    host = (host or "").strip().strip("[]")
    if issue == "dns":
        raise requests.exceptions.ConnectionError(f"DNS resolution failed for {host!r}")
    raise BlockedNonPublicHost(f"refusing to fetch a non-public host: {host}")


def _check_peer(sock) -> None:
    """Re-check the address we actually connected to (defeats DNS rebinding)."""
    try:
        peer = ipaddress.ip_address(str(sock.getpeername()[0]).split("%", 1)[0])
        ok = not _always_blocked(peer) and (_private_allowed() or _ip_is_public(peer))
    except (OSError, ValueError):
        ok = False
    if not ok:
        try:
            sock.close()
        finally:
            raise BlockedNonPublicHost("refusing to talk to a non-public address")


def _validated_addresses(host: str, port: int) -> list[str]:
    """Resolve `host` once and return its addresses, refusing the connection
    if any of them is non-public. The connection is then made to one of these
    exact addresses, so nothing private is ever dialed."""
    host = (host or "").strip().strip("[]")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise socket.gaierror(str(exc)) from exc
    addrs: list[str] = []
    for info in infos:
        a = info[4][0]
        if a not in addrs:
            addrs.append(a)
    if not addrs:
        raise socket.gaierror(f"no addresses for {host}")
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a.split("%", 1)[0])
            ok = not _always_blocked(ip) and (_private_allowed() or _ip_is_public(ip))
        except ValueError:
            ok = False
        if not ok:
            raise BlockedNonPublicHost("refusing to connect to a non-public address")
    return addrs


class _PreCheckedConnect:
    """Mixin: resolve and validate before connecting, then dial the validated
    address (TLS still verifies the certificate against the hostname), and
    re-check the connected peer as a second line of defence."""

    def _new_conn(self):
        name = self._dns_host
        last_exc = None
        for addr in _validated_addresses(name, self.port):
            self._dns_host = addr
            try:
                sock = super()._new_conn()
            except Exception as exc:  # try the next validated address
                last_exc = exc
                continue
            finally:
                self._dns_host = name
            _check_peer(sock)
            return sock
        raise last_exc


class _GuardedHTTPConnection(_PreCheckedConnect, HTTPConnection):
    pass


class _GuardedHTTPSConnection(_PreCheckedConnect, HTTPSConnection):
    pass


class _GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


NON_STREAM_MAX_BYTES = 5_000_000


class PublicOnlyAdapter(HTTPAdapter):
    """Checks the hostname before every hop (redirects included) and the
    connected peer address on every new connection. Guarded sessions never
    use a proxy (trust_env is off), so the peer check always applies. Every hop also waits its turn in the per-host throttle."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _GuardedHTTPPool, "https": _GuardedHTTPSPool}

    def send(self, request, **kwargs):  # called for every hop, redirects included
        host = urlparse(request.url).hostname
        assert_host_public_for_fetch(host)
        _polite_wait((host or "").lower())
        resp = super().send(request, **kwargs)
        if resp.is_redirect:
            # Requests reads a redirect's whole body before following it.
            # Discard it unread, so a hostile redirect cannot exhaust memory.
            resp._content = b""
            resp._content_consumed = True
            # Drop the connection instead of returning it to the pool with
            # an unread body: a same-host redirect (for example /sitemap.xml
            # to /sitemap_index.xml) would otherwise reuse a connection that
            # is still mid-response and fail with ResponseNotReady.
            conn = getattr(resp.raw, "connection", None)
            if conn is not None:
                conn.close()
            resp.close()
        elif not kwargs.get("stream"):
            # A non-streamed request would load the whole body; cap it.
            resp._content = read_capped(resp, NON_STREAM_MAX_BYTES)
            resp._content_consumed = True
        return resp


def _refuse_downgrade(resp, *args, **kwargs):
    """Never follow a redirect from https to plain http: whatever the first
    request carried (a query token, cookies) would then cross the network
    in clear text."""
    if resp.is_redirect and resp.request is not None and resp.request.url.lower().startswith("https://"):
        from urllib.parse import urljoin
        target = urljoin(resp.request.url, resp.headers.get("location", ""))
        if target.lower().startswith("http://"):
            resp.close()
            raise BlockedHost("refusing an https to http redirect")
    return resp


def guarded_session(user_agent: str | None = None) -> requests.Session:
    s = requests.Session()
    # Ignore HTTP(S)_PROXY and friends: a proxy resolves names itself, which
    # would skip the connected-address check below.
    s.trust_env = False
    s.max_redirects = 5
    s.hooks["response"].append(_refuse_downgrade)
    adapter = PublicOnlyAdapter()
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    if user_agent:
        s.headers["User-Agent"] = user_agent
    return s


def display_url(url: str) -> str:
    """A URL safe to show in reports, digests and logs: no user:password,
    no query string, no fragment (those can carry tokens). Fetches still use
    the full URL; only what people see is trimmed."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        p = urlsplit(url or "")
        host = p.hostname or ""
        port = p.port
    except ValueError:
        return "(url)"
    if not p.scheme or not host:
        return (url or "").split("?", 1)[0].split("#", 1)[0]
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    path = p.path
    if host.lower() == "hooks.slack.com":
        path = "/(redacted)"  # a Slack webhook's secret is its path
    return urlunsplit((p.scheme, netloc, path, "", ""))


_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>()]+")


def safe_error(exc: BaseException, limit: int = 200) -> str:
    """Exception text safe to save or show: any URL in it is trimmed with
    display_url (request errors often embed the full URL, tokens included)."""
    msg = _URL_IN_TEXT.sub(lambda m: display_url(m.group(0)), str(exc))
    return f"{type(exc).__name__}: {msg}"[:limit]


BODY_DEADLINE_S = 30  # whole-body limit; the socket timeout only covers each read


def _abort(resp) -> None:
    """Cut a response's connection, waking a read blocked on its socket."""
    try:
        sock = getattr(getattr(getattr(resp, "raw", None), "_connection", None), "sock", None)
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        getattr(resp, "close", lambda: None)()
    except Exception:
        pass


def drain(resp, max_bytes: int, deadline_s: float = BODY_DEADLINE_S,
          chunk_size: int = 65536) -> tuple[bytes, int] | None:
    """Read a streamed body up to max_bytes within an absolute deadline.

    The socket timeout only bounds each read, and one chunk can take many
    reads, so a server dripping a byte at a time could hold a worker for
    hours. The read runs in a helper thread; past the deadline the connection
    is cut and None is returned. Otherwise returns (body, bytes_read). Errors
    from the read are raised here. The response is always closed."""
    state: dict = {"chunks": [], "total": 0, "err": None}
    stop = threading.Event()

    def work() -> None:
        try:
            for chunk in resp.iter_content(chunk_size):
                if stop.is_set():
                    return
                state["chunks"].append(chunk)
                state["total"] += len(chunk)
                if state["total"] >= max_bytes:
                    return
        except BaseException as exc:  # handed to the caller below
            state["err"] = exc

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(max(deadline_s, 0))
    if t.is_alive():
        stop.set()
        _abort(resp)
        return None
    getattr(resp, "close", lambda: None)()
    if state["err"] is not None:
        raise state["err"]
    return b"".join(state["chunks"])[:max_bytes], state["total"]


def read_capped(resp, max_bytes: int = 5_000_000, deadline_s: float = BODY_DEADLINE_S) -> bytes:
    """Read a streamed response body, stopping at max_bytes. A body that takes
    longer than deadline_s in total raises a read timeout (see drain)."""
    got = drain(resp, max_bytes, deadline_s)
    if got is None:
        import requests
        raise requests.exceptions.ReadTimeout(f"body took longer than {deadline_s:g}s")
    return got[0]


def text_capped(resp, max_bytes: int = 5_000_000) -> str:
    data = read_capped(resp, max_bytes)
    enc = resp.encoding or "utf-8"
    try:
        return data.decode(enc, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
_JS_ESCAPES = {
    "<": "\\u003c",
    ">": "\\u003e",
    "&": "\\u0026",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
}


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def clean_text(value, limit: int = 0) -> str:
    """Text scraped from a watched site, made safe to store and print: control
    characters (including the ESC that starts terminal escape sequences) become
    spaces, edges are trimmed, and the length is capped when `limit` is set."""
    text = _CONTROL_CHARS.sub(" ", str(value if value is not None else "")).strip()
    return text[:limit].rstrip() if limit else text



_REPORT_FOOTER_BLOCK = re.compile(
    r"<!--GAMBIT_REPORT_FOOTER-->.*?<!--/GAMBIT_REPORT_FOOTER-->",
    re.DOTALL,
)


def report_footer_enabled() -> bool:
    """True unless GAMBIT_REPORT_FOOTER is an explicit off value. Default on."""
    value = os.environ.get("GAMBIT_REPORT_FOOTER", "1")
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def apply_report_footer(template: str) -> str:
    """Keep or drop the Powered by Gambit attribution in a report template."""
    if report_footer_enabled():
        return template.replace("<!--GAMBIT_REPORT_FOOTER-->", "").replace(
            "<!--/GAMBIT_REPORT_FOOTER-->", ""
        )
    return _REPORT_FOOTER_BLOCK.sub("", template)


def script_json(obj) -> str:
    """JSON that is safe to paste inside an inline <script> block."""
    text = json.dumps(obj)
    return re.sub(r"[<>&\u2028\u2029]", lambda m: _JS_ESCAPES[m.group(0)], text)


def fill_template(template: str, raw: dict[str, str], text: dict[str, str]) -> str:
    """Replace __TOKENS__ in one pass.

    `raw` values are inserted as-is (use script_json for data). `text` values
    are HTML-escaped. One pass means scraped content that happens to contain
    a token name is never substituted a second time.
    """
    values = dict(raw)
    values.update({k: html.escape(str(v), quote=True) for k, v in text.items()})
    pattern = re.compile("|".join(re.escape(k) for k in sorted(values, key=len, reverse=True)))
    return pattern.sub(lambda m: values[m.group(0)], template)
