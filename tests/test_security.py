#!/usr/bin/env python3
"""Security guards: private-network blocking, safe template output, Slack
escaping, spreadsheet formula injection. No network (IP literals only)."""
from __future__ import annotations

import json
import os
import shutil
import signal  # noqa: F401  (imported before any helper threads start)
import subprocess

import audit
import digest
import netguard

PASSED: list[str] = []


def check(label: str, cond: bool) -> None:
    assert cond, label
    PASSED.append(label)
    print(f"  ok  {label}")


def test_rootless_flag_refused_under_rootful_docker():
    from pathlib import Path as _P
    ep = (_P(__file__).resolve().parent.parent / "docker-entrypoint.sh").read_text()
    check("GAMBIT_ROOTLESS checks the uid map", "/proc/self/uid_map" in ep and "4294967295" in ep)
    check("and refuses to run as real root", "exit 1" in ep.split("/proc/self/uid_map", 1)[1].split("exec python")[0])
    check("a remapped or rootless namespace with an unwritable /data gets a clear warning",
          "userns-remap" in ep and "[ ! -w /data ]" in ep)
    check("the privilege drop also sets no-new-privs", "setpriv --no-new-privs" in ep)


def test_docker_data_dir_is_the_mounted_volume():
    from pathlib import Path as _P
    root = _P(__file__).resolve().parent.parent
    ep = (root / "docker-entrypoint.sh").read_text()
    check("the entrypoint pins GAMBIT_DATA_DIR to the /data volume", "export GAMBIT_DATA_DIR=/data" in ep)
    check("the image does not hard-code a watchlist path outside the data dir",
          "GAMBIT_WATCHLIST" not in (root / "Dockerfile").read_text())


def test_entrypoint_ids_are_normalized_before_root_checks():
    from pathlib import Path as _P
    ep = (_P(__file__).resolve().parent.parent / "docker-entrypoint.sh").read_text()
    body = ep[ep.index("    normid() {"):ep.index("    uid=\"$(normid")]
    body = "\n".join(l[4:] for l in body.splitlines())
    sh = shutil.which("sh")
    def norm(v):
        r = subprocess.run([sh, "-c", body + '\nnormid PUID "$1"', "sh", v], capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None
    check("00 normalizes to 0 so the root check catches it", norm("00") == "0")
    check("leading zeros are dropped", norm("0123") == "123")
    check("signs and words are refused", norm("+0") is None and norm("abc") is None and norm("") is None)
    check("absurd ids are refused", norm("99999999999") is None and norm("4294967296") is None)
    check("every valid 32-bit id is accepted", norm("1000000000") == "1000000000"
          and norm("4294967295") == "4294967295" and norm("0004294967294") == "4294967294")
    check("the data folder is made private to its owner", "chmod 700 /data" in ep and ep.count("chmod 700 /data") == 2)


def test_body_deadline_holds_while_a_read_is_blocked():
    import time as _t

    class Blocked:
        closed = False

        def iter_content(self, chunk_size=1):
            yield b"x"
            _t.sleep(3)  # one read stuck inside a chunk, as with a slow drip
            yield b"y"

        def close(self):
            Blocked.closed = True

    start = _t.monotonic()
    got = netguard.drain(Blocked(), 10**6, deadline_s=0.3)
    took = _t.monotonic() - start
    check("a read stuck past the whole-body deadline gives up", got is None and took < 2)
    check("and the response is closed", Blocked.closed)

    class Quick:
        def iter_content(self, chunk_size=1):
            yield b"abc"
            yield b"def"

        def close(self):
            pass

    check("a normal body is returned whole", netguard.drain(Quick(), 100, deadline_s=5) == (b"abcdef", 6))
    check("and capped at max_bytes", netguard.drain(Quick(), 4, deadline_s=5)[0] == b"abcd")

    class Broken:
        def iter_content(self, chunk_size=1):
            raise ConnectionError("reset")
            yield b""

        def close(self):
            pass

    try:
        netguard.drain(Broken(), 100, deadline_s=5)
        raised = False
    except ConnectionError:
        raised = True
    check("read errors still reach the caller", raised)


def test_internal_names_follow_the_private_network_switch():
    import page_monitor
    old = os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
    try:
        check("internal names are refused by default", page_monitor.normalize_url("https://wiki.internal/") is None)
        os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = "1"
        check("and allowed with GAMBIT_ALLOW_PRIVATE_NETWORKS=1",
              page_monitor.normalize_url("https://wiki.internal/") is not None)
    finally:
        os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
        if old is not None:
            os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = old


def test_r56_fixes():
    import ipaddress
    import re as _re
    import tempfile as _tf
    from pathlib import Path as _P
    import layoffs
    import watchdog
    root = _P(__file__).resolve().parent.parent
    df = (root / "Dockerfile").read_text()
    check("the image makes code and examples readable by the non-root user",
          "RUN chmod -R a+rX /app/gambit /app/examples" in df
          and df.index("RUN chmod -R a+rX") > df.index("COPY examples/ examples/"))
    # IPv6 forms that wrap a private IPv4 address are refused.
    for a in ("64:ff9b::a00:1", "64:ff9b::7f00:1", "2002:c0a8:101::1", "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2"):
        check(f"refuses {a}", not netguard._ip_is_public(ipaddress.ip_address(a)))
    check("a NAT64 form of a public address is fine", netguard._ip_is_public(ipaddress.ip_address("64:ff9b::5db8:d822")))
    # Local-use NAT64 (RFC 8215) only reaches a local translator, so it is
    # never public, whatever address it carries.
    for a in ("64:ff9b:1:a00:1::", "64:ff9b:1::5db8:d822", "64:ff9b:1:5db8:d8:2200::", "64:ff9b:1:ffff:ffff:ffff:ffff:ffff"):
        check(f"refuses local-use NAT64 {a}", not netguard._ip_is_public(ipaddress.ip_address(a)))
    # Decoding follows RFC 6052: for a /48 prefix the IPv4 bytes sit at bits
    # 48-63 and 72-87, skipping the u-octet at bits 64-71.
    cands = netguard._nat64_local_candidates(ipaddress.ip_address("64:ff9b:1:a9fe:a9:fe00::"))
    check("RFC 6052 /48 layout decodes 169.254.169.254", str(cands[0]) == "169.254.169.254")
    cands = netguard._nat64_local_candidates(ipaddress.ip_address("64:ff9b:1:a9fe:ffa9:fe00::"))
    check("the u-octet is skipped in the /48 layout", str(cands[0]) == "169.254.169.254")
    # Shared address space (carrier-grade NAT, some cloud metadata) is refused,
    # including through NAT64, whatever the Python version says about it.
    for a in ("100.64.0.1", "100.100.100.200", "100.127.255.254", "64:ff9b::6440:1"):
        check(f"refuses shared address {a}", not netguard._ip_is_public(ipaddress.ip_address(a)))
    check("100.128.0.1 is outside the shared range", netguard._ip_is_public(ipaddress.ip_address("100.128.0.1")))
    di = (root / ".dockerignore").read_text().splitlines()
    check("dockerignore re-includes the app and examples trees explicitly",
          all(x in di for x in ("!gambit/**", "!examples/**", "!requirements.txt", "!docker-entrypoint.sh")))
    # List names: a trailing newline is not accepted.
    check("a list name with a trailing newline is refused", not watchdog.valid_list_name("mine\n"))
    # Files are read and written as UTF-8 whatever the platform default is.
    for f in sorted((root / "gambit").glob("*.py")):
        mod, src = f.stem, f.read_text(encoding="utf-8")
        bare = [ln for ln in src.splitlines()
                if _re.search(r"\.(?:read_text|write_text)\(", ln) and "encoding" not in ln]
        check(f"{mod}.py sets an encoding on every read_text/write_text", not bare)
    # An upper-case URL scheme is still fetched as a URL.
    class S:
        hit = []

        def get(self, url, **k):
            S.hit.append(url)
            raise RuntimeError("stop")
    st: dict = {}
    layoffs.load_warn_feed("HTTPS://feed.example.com/warn.csv", session=S(), status=st)
    check("HTTPS:// is treated as a URL, not a file path", S.hit == ["HTTPS://feed.example.com/warn.csv"])
    # A relative warn_feed in a config file resolves against the config's folder.
    with _tf.TemporaryDirectory() as td:
        cfgp = _P(td) / "c.json"
        cfgp.write_text(json.dumps({"csv": "w.csv", "warn_feed": "feeds/warn.csv"}))
        got = watchdog.load_list_config(cfgp)
        check("a relative warn_feed resolves against the config folder",
              got["warn_feed"] == str((_P(td) / "feeds" / "warn.csv").resolve()))
        cfgp.write_text(json.dumps({"csv": "w.csv", "warn_feed": "https://feed.example.com/w.csv"}))
        check("a URL warn_feed is left alone",
              watchdog.load_list_config(cfgp)["warn_feed"] == "https://feed.example.com/w.csv")
    # Slack bodies are cut to fit, without a broken escape.
    long = "a & b " * 20_000
    body = digest.slack_body(long)
    check("a long Slack message is cut to the limit with a note",
          len(body) <= digest.SLACK_MAX_CHARS and body.endswith(digest.SLACK_CUT_NOTE))
    cut = body[: -len(digest.SLACK_CUT_NOTE)]
    check("and never ends inside an escape", not _re.search(r"&[a-z]{0,3}$", cut))
    check("a short message is untouched", digest.slack_body("hi & bye") == digest.slack_escape("hi & bye"))
    # Dashboard wording is neutral.
    dash = (root / "gambit" / "dashboard_template.html").read_text()
    for w in ("HOSTILE", "BELOW STANDARD", "DARK ", "PRIMED", "INVISIBLE", "target__", "class=\"target"):
        check(f"dashboard has no {w!r}", w not in dash)


def test_r57_fixes():
    from pathlib import Path as _P
    ep = (_P(__file__).resolve().parent.parent / "docker-entrypoint.sh").read_text()
    check("rootless Docker is detected from a non-identity uid map, without the flag",
          'identity_map" = "0"' in ep and "rootless_flag" in ep)
    text = digest.digest_text("c", "2026-11-30", [{"severity": "major", "company_name": "A", "domain": "a.example",
                                                  "label": "Changed", "summary": "see evil.example/x `now`"}],
                              False, page_citations=[{"company_name": "A", "url": "https://a.example/p",
                                                      "excerpt": "Visit https://evil.example *now*"}])
    check("scraped excerpts reach Slack as inline code", "`Visit https://evil.example *now*`" in text)
    check("scraped summaries too, with backticks neutralized", "`see evil.example/x 'now'`" in text)
    sent = {}

    class R:
        status_code = 200

        def close(self):
            pass

    class S:
        trust_env = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, **k):
            sent.update(json)
            return R()
    import requests as _rq
    orig = _rq.Session
    _rq.Session = lambda: S()
    try:
        digest.send_slack("https://hooks.slack.com/services/T0/B0/x", "hi")
    finally:
        _rq.Session = orig
    check("Slack link and media previews are off", sent.get("unfurl_links") is False and sent.get("unfurl_media") is False)


def test_markdown_changelog_escapes_link_syntax():
    import watchdog
    out = watchdog._md("[click](https://evil.example) <b>")
    check("Markdown link syntax in scraped text is escaped",
          "](" not in out.replace("\\]\\(", "") and "<b>" not in out)


def test_scraped_text_has_no_control_characters_and_is_bounded():
    import json as _json
    import digest
    import hiring
    import netguard
    import page_monitor
    esc = "\x1b]0;pwned\x07\x1b[31mred"
    check("clean_text turns control characters into spaces and caps the length",
          netguard.clean_text("a\x1bb\x00c\u2028d", 3) == "a b"
          and "\x1b" not in netguard.clean_text(esc))

    class R:
        status_code = 200
        text = ("<script type='application/ld+json'>" + _json.dumps(
            [{"@type": esc}, {"@type": ["X" * 500, "Organization"]}]
            + [{"@type": f"T{i}"} for i in range(100)]) + "</script>")
    _, _, types, _, _ = audit.check_homepage(R())
    check("JSON-LD types carry no control characters", all("\x1b" not in x and "\x07" not in x for x in types))
    check("JSON-LD types are capped in length and in number",
          all(len(x) <= audit.SCHEMA_TYPE_MAX_CHARS for x in types) and len(types) <= audit.SCHEMA_TYPES_MAX)

    post = hiring._post(esc, esc, esc, "2026-11-30")
    check("job board text carries no control characters",
          all("\x1b" not in v and "\x07" not in v for v in post.values()))
    ex = page_monitor._excerpt([{"field": "Title", "old": "a", "new": esc}])
    check("page excerpts carry no control characters", "\x1b" not in ex and "\x07" not in ex)
    check("the digest quoting strips terminal escapes too",
          "\x1b" not in digest.quoted(esc) and "\x1b" not in digest.event_line(
              {"severity": "major", "company_name": "A", "domain": "a.example", "label": "L", "summary": esc}))


def test_env_file_warns_when_dollar_reads_differently_in_compose():
    import contextlib
    import io
    import tempfile as _tf
    from pathlib import Path as _P
    import envfile
    text = "\n".join([
        "SMTP_PASSWORD=ab$cd",                 # 1: unquoted, Compose expands $cd
        "SINGLE='ab$cd'",                      # 2: same in both
        'DOUBLE_OK="for $$5"',                 # 3: $$ is a literal $ in both
        'DOUBLE_BAD="ab$cd"',                  # 4: Compose expands $cd
        "PLAIN=hello # costs $5",              # 5: the $ is in a comment
        "export TOKEN=x${HOME}y",              # 6: unquoted
        "NODOLLAR=abc",                        # 7
        "BACKSLASH_END='abc\\'",                # 8: Compose may read the \\' as an escape
        "BACKSLASH_MID=a\\b",                    # 9: unquoted backslash
        'DQ_ESC="say \\"hi\\""',                # 10: \\" is read the same in both
        'DQ_OTHER="a\\nb"',                      # 11: other double-quote escapes differ
    ])
    check("a $ or backslash that reads differently is flagged, other lines are not",
          envfile.dollar_lines(text) == [1, 4, 6, 8, 9, 11])
    with _tf.TemporaryDirectory() as td:
        f = _P(td) / ".env"
        f.write_text(text, encoding="utf-8")
        buf = io.StringIO()
        keys = ("SMTP_PASSWORD", "SINGLE", "DOUBLE_OK", "DOUBLE_BAD", "PLAIN", "TOKEN", "NODOLLAR",
                "BACKSLASH_END", "BACKSLASH_MID", "DQ_ESC", "DQ_OTHER")
        keep = {k: os.environ.get(k) for k in keys}
        try:
            with contextlib.redirect_stdout(buf):
                envfile.load_env_file(f)
        finally:
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        out = buf.getvalue()
    check("the warning names the line numbers", "line 1 " in out and "line 4 " in out and "line 6 " in out)
    check("the warning says to use single quotes", "single quotes" in out)
    check("the warning covers the backslash lines", "line 8 " in out and "line 9 " in out and "line 11 " in out)
    check("the warning never prints the value", "ab$cd" not in out and "HOME" not in out)


def test_env_file_is_read_without_running_shell_code():
    import tempfile as _tf
    from pathlib import Path as _P
    import envfile
    marker = _P(_tf.gettempdir()) / "gambit_envfile_should_not_exist"
    marker.unlink(missing_ok=True)
    text = "\n".join([
        "# comment",
        "",
        "export PLAIN=hello world # trailing comment",
        "SINGLE='p@ss$word#1 `touch " + str(marker) + "` $(id)'",
        'DOUBLE="say \\"hi\\" for $$5"',
        "DQ_CMD=\"$(touch " + str(marker) + ")\"",
        "UNCLOSED='oops",
        "1BAD=x",
        "no equals sign",
        "EMPTY=",
    ])
    vals, bad = envfile.parse_env_file(text)
    check("unquoted values drop a trailing comment", vals["PLAIN"] == "hello world")
    check("single-quoted values are taken exactly as written",
          vals["SINGLE"] == "p@ss$word#1 `touch " + str(marker) + "` $(id)")
    check("double quotes unescape \\\" and read $$ as $", vals["DOUBLE"] == 'say "hi" for $5')
    check("command substitution is kept as text, never run", vals["DQ_CMD"] == "$(touch " + str(marker) + ")")
    check("unreadable lines are reported by number", bad == [7, 8, 9])
    check("an empty value is allowed", vals["EMPTY"] == "")
    with _tf.TemporaryDirectory() as td:
        f = _P(td) / ".env"
        f.write_text(text, encoding="utf-8")
        keep = {k: os.environ.get(k) for k in ("SINGLE", "PLAIN", "DOUBLE", "DQ_CMD", "EMPTY")}
        os.environ["PLAIN"] = "from the shell"
        try:
            envfile.load_env_file(f)
            check("a variable already set in the shell wins over the file", os.environ["PLAIN"] == "from the shell")
            check("the others are loaded", os.environ["SINGLE"].startswith("p@ss$word#1"))
        finally:
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    check("nothing in the file was executed", not marker.exists())
    mk = (_P(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
    check("make run reads .env through --env-file", "--env-file $(ENV_FILE)" in mk and "$(ENV_ARG) run" in mk)
    readme = (_P(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    check("the README never sources .env", ". ./.env" not in readme and "set -a" not in readme)


def test_private_hosts_blocked():
    os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
    for host in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.1",
                 "169.254.169.254", "::1", "[::1]", "0.0.0.0", "::ffff:127.0.0.1",
                 "localhost", "printer.local", "db.internal", "", None):
        check(f"blocks {host!r}", not netguard.host_is_public(host))
    check("allows a public IP literal", netguard.host_is_public("93.184.216.34"))


def test_override():
    os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = "1"
    try:
        check("explicit opt-in allows private hosts", netguard.host_is_public("127.0.0.1"))
    finally:
        os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)


def test_adapter_refuses_before_sending():
    s = netguard.guarded_session()
    try:
        s.get("http://127.0.0.1:9/", timeout=1)
        ok = False
    except netguard.BlockedHost:
        ok = True
    check("guarded session refuses a loopback URL", ok)
    check("audit sessions are guarded",
          isinstance(audit.make_session().get_adapter("https://x.example"), netguard.PublicOnlyAdapter))


def test_script_json():
    out = netguard.script_json({"x": "</script><script>alert(1)</script>&\u2028"})
    check("no raw closing script tag", "</script" not in out.lower())
    check("no raw < > &", not any(c in out for c in "<>&"))
    check("line separator escaped", "\u2028" not in out)


def test_fill_template_single_pass_and_escape():
    tpl = "<title>__LABEL__</title><script>const D = __DATA__;</script>"
    html = netguard.fill_template(
        tpl,
        raw={"__DATA__": netguard.script_json({"s": "__LABEL__"})},
        text={"__LABEL__": "<b>Rivals</b>"},
    )
    check("text tokens are HTML-escaped", "&lt;b&gt;Rivals&lt;/b&gt;" in html)
    check("token text inside data is not substituted again", '"__LABEL__"' in html)


def test_slack_escape():
    t = digest.slack_escape("<!channel> <https://evil.example|click> & co")
    check("no raw angle brackets reach Slack", "<" not in t and ">" not in t)
    check("ampersand escaped", "&amp; co" in t)


def test_xlsx_formula_injection():
    for bad in ("=HYPERLINK(\"x\")", "+1", "-1+2", "@SUM(A1)", "\tx"):
        check(f"neutralizes {bad!r}", audit._xlsx_safe(bad).startswith("'"))
    check("plain text untouched", audit._xlsx_safe("Organization") == "Organization")
    check("numbers untouched", audit._xlsx_safe(5) == 5)


def test_dns_rebinding_peer_check():
    import http.server
    import threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    orig = netguard.assert_host_public_for_fetch
    netguard.assert_host_public_for_fetch = lambda h: None  # hop check passes; dial/peer still guard
    try:
        try:
            netguard.guarded_session().get(f"http://127.0.0.1:{port}/x", timeout=3)
            blocked = False
        except Exception as e:  # noqa: BLE001
            blocked = "non-public" in str(e)
        check("a connection that lands on a private address is refused", blocked)
        check("no request reached the private server", hits == [])
    finally:
        netguard.assert_host_public_for_fetch = orig
        srv.shutdown()


def test_private_address_is_never_dialed():
    import socket
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(5)
    lst.setblocking(False)
    port = lst.getsockname()[1]
    orig = netguard.assert_host_public_for_fetch
    netguard.assert_host_public_for_fetch = lambda h: None  # hop check passes; dial/peer still guard
    try:
        try:
            netguard.guarded_session().get(f"http://127.0.0.1:{port}/x", timeout=3)
            blocked = False
        except Exception as e:  # noqa: BLE001
            blocked = "non-public" in str(e)
        try:
            lst.accept()[0].close()
            dialed = True
        except BlockingIOError:
            dialed = False
        check("a private address is refused before connecting", blocked)
        check("no TCP connection was even opened", not dialed)
    finally:
        netguard.assert_host_public_for_fetch = orig
        lst.close()


def test_warn_feed_is_guarded():
    import layoffs
    check("WARN feed refuses a loopback URL", layoffs.load_warn_feed("http://127.0.0.1:9/feed.csv") == [])


def test_throttle_runs_in_adapter():
    check("politeness throttle is shared with audit", audit._polite_wait is netguard._polite_wait)


def test_guarded_sessions_ignore_env_proxies():
    check("guarded sessions do not read proxy settings", netguard.guarded_session().trust_env is False)


def test_warn_feed_url_is_redacted_in_logs():
    import watchdog
    red = watchdog._redact_url("https://user:pw@feeds.example/warn.csv?token=abc")
    check("credentials and query are dropped", red == "https://feeds.example/warn.csv")


def test_csv_header_detection_uses_first_row():
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "w.csv"
        p.write_text("domainsrus.example,Domains R Us\nurlbox.example,URL Box\n")
        rows = audit.load_domains(p)
        check("a headerless list keeps its first row", [r["domain"] for r in rows] == ["domainsrus.example", "urlbox.example"])
        p.write_text("domain,company_name\nnorthwind.example,Northwind\n")
        check("a real header is still detected", [r["domain"] for r in audit.load_domains(p)] == ["northwind.example"])


def test_homepage_server_error_is_a_scan_gap():
    class R:
        def __init__(self, code):
            self.status_code = code
            self.text = ""
            self.headers = {}
    orig = audit.fetch
    audit.fetch = lambda url, session, retries=2, **k: R(503)
    try:
        a = audit.audit_domain("flaky.example")
    finally:
        audit.fetch = orig
    check("a 503 homepage is recorded as an error, not as a site with no signals",
          a.error.startswith("Temporary error") and a.ai_readiness_score == 0)


def test_short_csv_rows_are_skipped():
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "w.csv"
        p.write_text("company_name,domain\nOnly A Name\nNorthwind,northwind.example\n")
        check("a short row does not abort the scan",
              [r["domain"] for r in audit.load_domains(p)] == ["northwind.example"])


def test_redirect_and_unstreamed_bodies_are_never_read_whole():
    import http.server
    import threading
    sent = {"r": 0, "big": 0}
    chunk = b"x" * 65536
    limit = 200 * 1024 * 1024

    class H(http.server.BaseHTTPRequestHandler):
        def _flood(self, key, status, extra=()):
            self.send_response(status)
            for k, v in extra:
                self.send_header(k, v)
            self.send_header("Content-Length", str(limit))
            self.end_headers()
            try:
                while sent[key] < limit:
                    self.wfile.write(chunk)
                    sent[key] += len(chunk)
            except OSError:
                pass

        def do_GET(self):
            if self.path == "/r":
                self._flood("r", 302, [("Location", "/ok")])
            elif self.path == "/big":
                self._flood("big", 200)
            else:
                self.send_response(200)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"fine")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = "1"
    try:
        r = netguard.guarded_session().get(f"http://127.0.0.1:{port}/r", timeout=10)
        check("a redirect with a huge body is followed", r.status_code == 200 and r.content == b"fine")
        check("the redirect body was not read (fetch hung up early)", sent["r"] < 50 * 1024 * 1024)
        r = netguard.guarded_session().get(f"http://127.0.0.1:{port}/big", timeout=10)
        check("an unstreamed response body is capped",
              len(r.content) <= netguard.NON_STREAM_MAX_BYTES)
    finally:
        os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
        srv.shutdown()


def test_http11_same_host_redirect_with_unread_body():
    """HTTP/1.1 keep-alive plus an unread redirect body must not break the follow-up hop."""
    import http.server
    import threading
    sent = {"redirect_body": 0}
    chunk = b"x" * 65536
    limit = 200 * 1024 * 1024

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/sitemap.xml":
                self.send_response(302)
                self.send_header("Location", "/sitemap_index.xml")
                self.send_header("Content-Length", str(limit))
                self.end_headers()
                try:
                    while sent["redirect_body"] < limit:
                        self.wfile.write(chunk)
                        sent["redirect_body"] += len(chunk)
                except OSError:
                    pass
            elif self.path == "/sitemap_index.xml":
                self.send_response(200)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"fine")
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = "1"
    try:
        r = netguard.guarded_session().get(
            f"http://127.0.0.1:{port}/sitemap.xml", timeout=10)
        check("an HTTP/1.1 same-host redirect is followed to the target",
              r.status_code == 200 and r.content == b"fine")
        check("the redirect body was not read whole", sent["redirect_body"] < 50 * 1024 * 1024)
    finally:
        os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
        srv.shutdown()


def test_dns_resolution_failure_is_a_transport_error():
    import socket
    orig = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(socket.gaierror(8, "nxdomain"))
    try:
        try:
            netguard.assert_host_public_for_fetch("nxdomain.example.test")
            raised = None
        except Exception as exc:  # noqa: BLE001
            raised = exc
        import requests
        check("DNS failure raises ConnectionError", isinstance(raised, requests.exceptions.ConnectionError))
    finally:
        socket.getaddrinfo = orig


def test_metadata_addresses_stay_blocked_even_with_private_networks_allowed():
    import http.server
    import ipaddress
    import socket
    import threading
    import requests
    meta = ("169.254.169.254", "169.254.0.7", "fd00:ec2::254", "fe80::1", "100.100.100.200",
            "168.63.129.16", "192.0.0.192", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe",
            "2002:a9fe:a9fe::1",
            # Local-use NAT64 (RFC 8215) in each RFC 6052 layout: /48, /56, /64, /96.
            "64:ff9b:1:a9fe:a9:fe00::", "64:ff9b:1:a9fe:ffa9:fe00::", "64:ff9b:1:6464:64:c800::",
            "64:ff9b:1:a8:3f:8110::", "64:ff9b:1:c0:0:c0::",
            "64:ff9b:1:00a9:00fe:a9fe::", "64:ff9b:1:0:a9:fea9:fe00:0",
            "64:ff9b:1::a9fe:a9fe", "64:ff9b:1::6464:64c8")
    old = os.environ.get("GAMBIT_ALLOW_PRIVATE_NETWORKS")
    os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = "1"
    orig_gai = socket.getaddrinfo
    try:
        for a in meta:
            check(f"{a} is refused with the private-network switch on", not netguard.host_is_public(a))
        for a in ("127.0.0.1", "10.1.2.3", "192.168.1.5", "172.16.0.9", "100.64.0.1", "64:ff9b:1:a01:2:300::"):
            check(f"{a} is still allowed by the switch", netguard.host_is_public(a))
        # A name that resolves to a metadata address is refused too.
        socket.getaddrinfo = lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 0))]
        check("a hostname resolving to metadata is refused", not netguard.host_is_public("metadata.example"))
        try:
            netguard._validated_addresses("metadata.example", 80)
            refused = False
        except netguard.BlockedHost:
            refused = True
        check("dialing a name that resolves to metadata is refused", refused)
        socket.getaddrinfo = lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port or 0))]
        check("a name that resolves to a private address is allowed by the switch",
              netguard.host_is_public("intranet.example")
              and netguard._validated_addresses("intranet.example", 80) == ["10.1.2.3"])
        socket.getaddrinfo = orig_gai

        class FakeSock:
            closed = False
            def __init__(self, ip): self.ip = ip
            def getpeername(self): return (self.ip, 80)
            def close(self): self.closed = True
        bad = FakeSock("169.254.169.254")
        try:
            netguard._check_peer(bad)
            refused = False
        except netguard.BlockedHost:
            refused = True
        check("the connected peer is re-checked and refused", refused and bad.closed)
        netguard._check_peer(FakeSock("10.1.2.3"))  # a private peer is fine with the switch on

        # A redirect to a metadata address is refused on the hop, nothing is dialed.
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", self.server.target)
                self.send_header("Content-Length", "0")
                self.end_headers()
            def log_message(self, *a): pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for target in ("http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/latest/"):
                srv.target = target
                try:
                    netguard.guarded_session().get(f"http://127.0.0.1:{srv.server_address[1]}/", timeout=5)
                    got = "fetched"
                except requests.exceptions.InvalidURL:
                    got = "refused"
                except Exception as exc:  # any other failure is not the guard
                    got = type(exc).__name__
                check(f"a redirect to {target} is refused", got == "refused")
        finally:
            srv.shutdown()
    finally:
        socket.getaddrinfo = orig_gai
        if old is None:
            os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
        else:
            os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = old
    # Without the switch, nothing changes: private is refused, metadata is too.
    os.environ.pop("GAMBIT_ALLOW_PRIVATE_NETWORKS", None)
    check("without the switch metadata and private stay refused",
          not netguard.host_is_public("169.254.169.254") and not netguard.host_is_public("10.1.2.3"))
    if old is not None:
        os.environ["GAMBIT_ALLOW_PRIVATE_NETWORKS"] = old


def test_scraped_names_cannot_inject_markdown_or_terminal_escapes():
    import tempfile
    from pathlib import Path
    import digest
    import watchdog
    md = watchdog._md("Evil *bold* _it_ `code` #h\\ [x](http://a.example/p)\nNEXT LINE\r\n- item")
    check("markdown emphasis, code, headings and links are escaped",
          all(x in md for x in ("\\*bold\\*", "\\_it\\_", "\\`code\\`", "\\#h", "\\[x\\]\\(")))
    check("a URL is not left auto-linkable", "http://" not in md)
    check("newlines cannot start a new Markdown block", "\n" not in md and "\r" not in md)
    line = digest.event_line({"company_name": "Acme\x1b[31mRED\x07", "domain": "a.example\x1b]0;x\x07",
                              "severity": "major", "label": "L", "summary": "s"})
    check("an event line carries no control characters", all(ord(c) >= 32 for c in line))
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        d = watchdog.history_dir(root, "x")
        (d / "events").mkdir(parents=True, exist_ok=True)
        path = watchdog.save_events(root, "x", "2026-01-01", [{"type": "t"}], None)
        check("events are saved as valid JSON", json.loads(path.read_text())["events"] == [{"type": "t"}])
        check("no temp file is left behind", not list((d / "events").glob("*.tmp")))
        orig = os.replace
        def boom(*a, **k): raise OSError("disk full")
        os.replace = boom
        try:
            try:
                watchdog.save_events(root, "x", "2026-01-01", [{"type": "NEW"}], None)
            except OSError:
                pass
        finally:
            os.replace = orig
        check("a failed write leaves the earlier events file intact",
              json.loads(path.read_text())["events"] == [{"type": "t"}])
    tpl = (Path(__file__).resolve().parent.parent / "gambit" / "dashboard_template.html").read_text()
    check("the dashboard Copy button falls back when the clipboard API is unavailable (file://)",
          "execCommand('copy')" in tpl and "window.isSecureContext" in tpl and "window.prompt" in tpl)


def test_install_note_and_wording_after_cleanup():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    readme = (root / "README.md").read_text()
    line = next(l for l in readme.splitlines() if "sudo apt install" in l)
    check("the install line also installs make", "python3-venv make" in line)
    smtp = next(l for l in readme.splitlines() if l.startswith("| `SMTP_STARTTLS`"))
    check("the README says STARTTLS off sends the digest unencrypted", "unencrypted" in smtp)
    import re as _re
    files = [p for p in list((root / "gambit").glob("*")) + list((root / "docs").glob("*.md")) + [root / "README.md"]
             if p.is_file()]
    hits = [str(p.relative_to(root)) for p in files
            if any(t in p.read_text(errors="ignore").lower()
                   for t in ("competitive intel", "competitive-intel", "hiring/firing"))
            or _re.search(r"\bfiring\b", p.read_text(errors="ignore"), _re.I)]
    check("no internal 'competitive intel' or 'firing' wording is left", hits == [])
    dash = (root / "gambit" / "dashboard_template.html").read_text()
    check("the dashboard has no Findings tab without a handler",
          ">Findings</button>" not in dash)
    check("the print button is labeled Print", "window.print()" in dash
          and _re.search(r"window\.print\(\)[^>]*>.*?Print\s*</button>", dash, _re.S) is not None
          and not _re.search(r"window\.print\(\)[^>]*>.*?\bBrief\s*</button>", dash, _re.S))


def test_readme_documents_read_caps_and_first_baseline_restart():
    from pathlib import Path
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    check("the 500 KB read cap is documented", "500 KB" in readme and "5 MB" in readme)
    check("the first_baseline restart message is documented",
          "first_baseline.json" in readme and "still says \"baseline saved\"" in readme)
    check("the sitemap rule is documented", "listed in `robots.txt`" in readme)
    check("the missing-watchlist scheduler behaviour is documented", "No watchlist, no scheduler" in readme)


def test_unknown_tz_is_reported_not_silent():
    import io
    import contextlib
    import clock
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Not/AZone"
    clock._warned_tz = False
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            d1 = clock.today_iso()
            clock.today_iso()
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        clock._warned_tz = False
    check("an unknown TZ still yields a date", len(d1) == 10)
    check("and warns once", err.getvalue().count("not a known time zone") == 1)


def test_docker_build_context_is_an_allowlist():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    lines = [ln.strip() for ln in (root / ".dockerignore").read_text().splitlines()
             if ln.strip() and not ln.startswith("#")]
    check(".dockerignore excludes everything by default", lines[0] == "*")
    allowed = {ln[1:].removesuffix("/**").rstrip("/") for ln in lines if ln.startswith("!")}
    check("only app files are sent to the builder",
          allowed == {"requirements.txt", "gambit", "examples", "docker-entrypoint.sh"})


def test_saved_errors_never_carry_url_tokens():
    import requests
    exc = requests.ConnectionError("HTTPSConnectionPool: Max retries exceeded with url: "
                                   "https://a.example/p?token=s3cret (Caused by timeout)")
    msg = netguard.safe_error(exc)
    check("an error message keeps its type but drops URL tokens",
          msg.startswith("ConnectionError") and "s3cret" not in msg and "https://a.example/p" in msg)
    import page_monitor
    rec = page_monitor._error_page({"url": "https://a.example/p?key=s3cret", "kind": "watchlist"}, exc)
    check("a page error record carries neither the raw URL nor the raw error",
          "s3cret" not in json.dumps(rec))


def test_https_is_never_downgraded():
    import types
    req = types.SimpleNamespace(url="https://a.example/p?token=s3cret")
    resp = types.SimpleNamespace(is_redirect=True, request=req, headers={"location": "http://a.example/p"},
                                 close=lambda: None)
    try:
        netguard._refuse_downgrade(resp)
        refused = False
    except netguard.BlockedHost:
        refused = True
    check("an https to http redirect is refused", refused)
    ok = types.SimpleNamespace(is_redirect=True, request=req, headers={"location": "/q"}, close=lambda: None)
    check("an https to https redirect is allowed", netguard._refuse_downgrade(ok) is ok)
    check("guarded sessions install the downgrade check",
          netguard._refuse_downgrade in netguard.guarded_session().hooks["response"])
    import page_monitor
    seen = []
    page_monitor.fetch_page("https://a.example/p?token=s3cret", fetch=lambda u: seen.append(u) or None)
    check("a monitored https URL is never retried over http", seen == ["https://a.example/p?token=s3cret"])
    seen.clear()

    def _unreachable(u):
        seen.append(u)
        raise ConnectionError("connection refused")

    page_monitor.fetch_page("https://a.example/", fetch=_unreachable,
                            allow_http_fallback=True)
    check("a watchlist homepage may still fall back to http when HTTPS is unreachable",
          seen == ["https://a.example/", "http://a.example/"])
    seen.clear()
    page_monitor.fetch_page("https://a.example/", fetch=lambda u: seen.append(u) or None,
                            allow_http_fallback=True)
    check("an HTTPS 4xx or 5xx response is not retried over http",
          seen == ["https://a.example/"])


def test_reports_load_nothing_from_the_network():
    """Opening a report must not contact any third party (fonts, scripts,
    images): it would leak the reader's IP and break the offline demo."""
    import re
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent / "gambit"
    for name in ("dashboard_template.html", "briefing_template.html"):
        text = (base / name).read_text(encoding="utf-8")
        tags = re.findall(r"<(link|script|img|iframe|source|video|audio|object|embed)\b[^>]*>", text, re.I)
        ext = [m.group(0) for m in re.finditer(r"<(?!a\b)[a-z]+[^>]*\b(?:src|href)=[\"']?(?:https?:)?//[^>]*>", text, re.I)]
        check(f"{name} loads no external resources", not ext and not re.search(r"@import|url\(\s*['\"]?(?:https?:)?//", text))
        check(f"{name} has a CSP that blocks network loads",
              "default-src 'none'" in text and "connect-src" not in text)
        check(f"{name} has no external <link>/<script src>", not [t for t in tags if t.lower() in ("link",)])


def test_written_files_are_private_without_the_cli_umask():
    import stat
    import tempfile
    from pathlib import Path
    import watchdog
    old = os.umask(0o022)
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            watchdog._atomic_write(td / "snap.json", "{}")
            audit.write_html([audit.DomainAudit(domain="x.test")], td / "r.html")
            audit.write_xlsx([audit.DomainAudit(domain="x.test")], td / "r.xlsx")
            for f in ("snap.json", "r.html", "r.xlsx"):
                mode = stat.S_IMODE((td / f).stat().st_mode)
                check(f"{f} is 0600 even under umask 022", mode == 0o600)
    finally:
        os.umask(old)
    for mod in ("audit", "watchdog", "digest", "demo_generate", "demo_watchdog"):
        import importlib
        import inspect
        m = importlib.import_module(mod)
        check(f"{mod} CLI sets umask 077", "os.umask(0o077)" in inspect.getsource(m.main))


def test_report_footer_toggle():
    """Generated HTML reports include a 'Powered by Gambit' footer by default
    and omit it when GAMBIT_REPORT_FOOTER is an explicit off value."""
    import tempfile
    from pathlib import Path
    import watchdog

    old = os.environ.pop("GAMBIT_REPORT_FOOTER", None)

    def _audit(path):
        audit.write_html([audit.DomainAudit(domain="x.test")], path)
        return path.read_text(encoding="utf-8")

    def _brief(path):
        watchdog.write_briefing_html(
            [],
            list_name="mine",
            cohort_label="Cohort",
            old_date="2026-07-20",
            new_date="2026-07-27",
            old_records=[],
            new_records=[],
            path=path,
            brand_line="Gambit · AI readiness watch",
        )
        return path.read_text(encoding="utf-8")

    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            on_audit = _audit(td / "audit-default.html")
            on_brief = _brief(td / "brief-default.html")
            check("audit report includes the Powered by Gambit footer by default",
                  "Powered by Gambit" in on_audit and "github.com/Enkilabs-io/gambit" in on_audit)
            check("briefing includes the Powered by Gambit footer by default",
                  "Powered by Gambit" in on_brief and "github.com/Enkilabs-io/gambit" in on_brief)

            os.environ["GAMBIT_REPORT_FOOTER"] = "0"
            off_audit = _audit(td / "audit-off.html")
            off_brief = _brief(td / "brief-off.html")
            check("audit report omits the footer when GAMBIT_REPORT_FOOTER=0",
                  "Powered by Gambit" not in off_audit and "github.com/Enkilabs-io/gambit" not in off_audit)
            check("briefing omits the footer when GAMBIT_REPORT_FOOTER=0",
                  "Powered by Gambit" not in off_brief and "github.com/Enkilabs-io/gambit" not in off_brief)
            check("audit report keeps the brand line when the footer is off",
                  "Gambit · AI readiness audit" in off_audit)
            check("briefing keeps the brand line when the footer is off",
                  "Gambit · AI readiness watch" in off_brief)

            for off_val in ("off", "false", "no", "OFF"):
                os.environ["GAMBIT_REPORT_FOOTER"] = off_val
                body = _audit(td / f"audit-{off_val}.html")
                check(f"audit report omits the footer when GAMBIT_REPORT_FOOTER={off_val}",
                      "Powered by Gambit" not in body)

            os.environ["GAMBIT_REPORT_FOOTER"] = "1"
            back = _audit(td / "audit-on.html")
            check("audit report includes the footer when GAMBIT_REPORT_FOOTER=1",
                  "Powered by Gambit" in back and "github.com/Enkilabs-io/gambit" in back)
    finally:
        if old is None:
            os.environ.pop("GAMBIT_REPORT_FOOTER", None)
        else:
            os.environ["GAMBIT_REPORT_FOOTER"] = old


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"All {len(PASSED)} security assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
