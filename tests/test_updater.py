#!/usr/bin/env python3
"""Update-checker tests (Linux, no Mac needed). A real local HTTPS server (self-signed cert, trusted only inside
the tests) plays the update feed / GitHub Releases / download host, so TLS, redirects, size caps, streaming,
SHA-256 verification and the /api/updates/* routes are exercised end to end."""
import hashlib, http.server, json, os, plistlib, re, socket, ssl, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-upd-")
os.environ["HOME"] = TMP
os.environ["B2O_UPDATE_CHECK"] = "1"   # the desktop default (automatic checks on) even on a Linux CI runner
sys.path[:0] = [ROOT]

import app_core, camera, netutil, ui_server, updater  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


def raises(exc, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc as error:
        return error
    except Exception as error:  # wrong type
        print("   unexpected", type(error).__name__, error)
        return None
    return None


# ---------------------------------------------------------------- TLS fixtures
def make_cert(name):
    key, crt = os.path.join(TMP, name + ".key"), os.path.join(TMP, name + ".crt")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "2",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return key, crt


KEY_A, CRT_A = make_cert("a")
KEY_B, CRT_B = make_cert("b")
updater._ssl_context = lambda: ssl.create_default_context(cafile=CRT_A)   # trust only fixture A

PAYLOAD = (b"B2O-DMG-PAYLOAD-" + bytes(range(256))) * 3000   # ~780 KB -> several progress callbacks
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()
state = {"seen_ua": [], "payload": PAYLOAD, "paths": []}


updater.platform.mac_ver = lambda: ("14.5", ("", "", ""), "arm64")   # pretend to be a Mac on macOS 14.5


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):   # clients hanging up mid-response is part of the tests
        pass


class Feed(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def base(self):
        return f"https://127.0.0.1:{self.server.server_address[1]}"

    def do_GET(self):
        state["seen_ua"].append(self.headers.get("User-Agent"))
        state["paths"].append(self.path)
        b = self.base()
        p = self.path
        dl = b + "/dl/Browser2ONVIF-2.1.0-macOS.dmg"
        if p == "/updates.json":
            return self.reply(200, {"version": "2.1.0", "published_at": "2026-12-20T00:00:00Z", "release_notes": "Fixes <b>things</b>\n<script>alert(1)<" + "/script>",
                                    "download_url": dl, "sha256": PAYLOAD_SHA.upper(), "release_page_url": b + "/releases/2.1.0", "min_macos_version": "12.3"})
        if p == "/updates-same.json":
            return self.reply(200, {"version": "v2.0.0", "published_at": "2026-12-01T00:00:00Z", "release_notes": "same"})
        if p == "/updates-older.json":
            return self.reply(200, {"version": "1.9.9"})
        if p == "/updates-beta.json":
            return self.reply(200, {"version": "2.1.0-beta.1", "download_url": dl})
        if p == "/updates-newmac.json":
            return self.reply(200, {"version": "3.0.0", "download_url": dl, "min_macos_version": "99.0"})
        if p == "/updates-nodl.json":
            return self.reply(200, {"version": "2.2.0", "release_page_url": b + "/releases/2.2.0"})
        if p == "/updates-badsha.json":
            return self.reply(200, {"version": "2.2.0", "download_url": dl, "sha256": "nothex"})
        if p == "/updates-httpdl.json":
            return self.reply(200, {"version": "2.2.0", "download_url": "http://example.com/a.dmg"})
        if p == "/updates-badver.json":
            return self.reply(200, {"version": "banana"})
        if p == "/updates-wrongsha.json":
            return self.reply(200, {"version": "2.1.0", "download_url": dl, "sha256": "0" * 64})
        if p == "/updates-nosha.json":
            return self.reply(200, {"version": "2.1.0", "download_url": dl})
        if p == "/updates-mac.json":
            return self.reply(200, {"version": "2.1.0", "published_at": "2027-06-01T00:00:00Z", "download_url": dl})
        if p == "/gh/latest":
            return self.reply(200, {"tag_name": "v2.1.0", "name": "2.1.0", "body": "## Notes\n- one\n- two", "html_url": b + "/releases/tag/v2.1.0",
                                    "published_at": "2026-12-20T12:00:00Z", "draft": False, "prerelease": False,
                                    "assets": [{"name": "source.zip", "browser_download_url": b + "/dl/source.zip"},
                                               {"name": "Browser2ONVIF-2.1.0-macOS.dmg.sha256", "browser_download_url": b + "/dl/Browser2ONVIF-2.1.0-macOS.dmg.sha256"},
                                               {"name": "Browser2ONVIF-2.1.0-macOS.dmg", "browser_download_url": dl}]})
        if p == "/gh/nodmg":
            return self.reply(200, {"tag_name": "v2.1.0", "body": "x", "html_url": b + "/r", "published_at": "2026-12-20T12:00:00Z", "assets": []})
        if p == "/gh/nosha":
            return self.reply(200, {"tag_name": "2.1.0", "body": "x", "html_url": b + "/r", "assets": [{"name": "B2O.dmg", "browser_download_url": dl}]})
        if p == "/gh/missingsha":   # advertises a checksum asset that then 404s
            return self.reply(200, {"tag_name": "v2.1.0", "body": "x", "html_url": b + "/r",
                                    "assets": [{"name": "B2O.dmg", "browser_download_url": dl}, {"name": "B2O.dmg.sha256", "browser_download_url": b + "/nope.sha256"}]})
        if p == "/gh/list":
            return self.reply(200, [{"tag_name": "v3.0.0-rc.1", "prerelease": True}, {"tag_name": "v2.1.0", "body": "listed", "html_url": b + "/r"}])
        if p == "/gh/prelist":
            mk = lambda v: {"tag_name": "v" + v, "prerelease": True, "body": v, "html_url": b + "/r/" + v,
                            "assets": [{"name": "Browser2ONVIF-" + v + "-alpha-macOS.dmg", "browser_download_url": b + "/dl/" + v + "-alpha-macOS.dmg"}]}
            return self.reply(200, [mk("2.0.0-alpha.1"), mk("2.0.0-alpha.3"), dict(mk("2.0.0-alpha.9"), draft=True), mk("2.0.0-alpha.2")])
        if p == "/gh/emptylist":
            return self.reply(200, [])
        if p == "/gh/ratelimit":
            return self.reply(403, {"message": "API rate limit exceeded"})
        if p == "/dl/Browser2ONVIF-2.1.0-macOS.dmg.sha256":
            return self.reply(200, f"{PAYLOAD_SHA}  Browser2ONVIF-2.1.0-macOS.dmg\n".encode(), "text/plain")
        if p == "/bigsha":
            return self.reply(200, b"a" * 20000, "text/plain")
        if p == "/huge.json":
            return self.reply(200, b'{"version": "9.9.9", "release_notes": "' + b"x" * 600000 + b'"}')
        if p == "/huge-nolen.json":   # no Content-Length: the cap must still hold
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(b'{"version": "9.9.9", "release_notes": "' + b"x" * 600000 + b'"}')
            self.close_connection = True
            return None
        if p == "/notjson":
            return self.reply(200, b"<html>hello</html>", "text/html")
        if p == "/wrongshape":
            return self.reply(200, {"hello": "world"})
        if p == "/hang":
            time.sleep(2.5)
            return self.reply(200, {"version": "9.9.9"})
        if p == "/redir-ok":
            return self.reply(302, b"", extra={"Location": "/updates.json"})
        if p == "/redir-http":
            return self.reply(302, b"", extra={"Location": f"http://127.0.0.1:{self.server.server_address[1]}/updates.json"})
        if p == "/redir-file":
            return self.reply(302, b"", extra={"Location": "file:///etc/passwd"})
        if p == "/redir-loop":
            return self.reply(302, b"", extra={"Location": "/redir-loop"})
        if p == "/dl/short.dmg":
            self.send_response(200); self.send_header("Content-Length", "5000"); self.end_headers()
            self.wfile.write(b"x" * 100); self.wfile.flush(); self.close_connection = True
            return None
        if p == "/dl/empty.dmg":
            return self.reply(200, b"", "application/octet-stream")
        if p.startswith("/dl/"):
            return self.reply(200, state["payload"], "application/octet-stream")
        if p.startswith("/releases/"):
            return self.reply(200, b"page", "text/html")
        return self.reply(404, {"message": "Not Found"})


def serve(key, crt):
    srv = QuietServer(("127.0.0.1", 0), Feed)
    srv.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"https://127.0.0.1:{srv.server_address[1]}"


SRV, BASE = serve(KEY_A, CRT_A)
SRV_B, BASE_B = serve(KEY_B, CRT_B)   # a server whose cert the app does not trust


def check(path, current="2.0.0", **kw):
    return updater.check_for_update(BASE + path, current, **kw)


# ================================================================ versions
section("version parsing & comparison")
ok(updater.APP_VERSION == "2.0.0", "APP_VERSION fallback is 2.0.0")
ok(updater.parse_version("v2.1.0") == (2, 1, 0, ()) and updater.parse_version("2.0.1") == (2, 0, 1, ()), "parse v2.1.0 and 2.0.1")
ok(updater.parse_version("2.1.0-beta.1") == (2, 1, 0, ("beta", 1)), "parse 2.1.0-beta.1")
ok(updater.parse_version("2.1") == (2, 1, 0, ()) and updater.parse_version(" V3 ") == (3, 0, 0, ()), "short forms and whitespace/uppercase V")
ok(updater.parse_version("2.1.0+build5") == (2, 1, 0, ()), "build metadata ignored")
for bad in ("", "banana", "2.x.1", "v", "2.1.0-", None, "1.2.3.4"):
    ok(raises(ValueError, updater.parse_version, bad) is not None, f"parse_version rejects {bad!r}")
n = updater.is_newer_version
ok(n("2.1.0", "2.0.0") and n("v2.0.1", "2.0.0") and n("3.0.0", "2.9.9") and n("2.10.0", "2.9.0"), "newer: minor/patch/major, numeric not lexical")
ok(not n("2.0.0", "2.0.0") and not n("1.9.9", "2.0.0") and not n("v2.0.0", "2.0.0"), "not newer: equal, older, v-prefix equal")
ok(n("2.1.0", "2.1.0-beta.1") and not n("2.1.0-beta.1", "2.1.0"), "prerelease < stable of the same core version")
ok(n("2.1.0-beta.2", "2.1.0-beta.1") and n("2.1.0-beta.10", "2.1.0-beta.2") and n("2.1.0-rc.1", "2.1.0-beta.9"), "prerelease ordering (numeric, then alphabetic)")
ok(n("2.1.0-beta.1.1", "2.1.0-beta.1") and n("2.1.0-beta", "2.1.0-1") and not n("2.1.0-alpha", "2.1.0-beta"), "semver identifier rules")
ok(n("2.1.1-beta.1", "2.1.0") and not n("2.0.9-rc.1", "2.1.0"), "prerelease of a higher core still beats lower stable")
ok(not n("banana", "2.0.0") and not n("2.1.0", "banana"), "garbage never counts as newer")
ok(updater.compare_versions("2.1.0", "2.1.0") == 0 and updater.compare_versions("2.1.0-beta.1", "2.1.0-beta.1") == 0, "compare_versions equality")

section("current version from Info.plist")
plist = os.path.join(TMP, "Info.plist")
with open(plist, "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "2.3.4", "CFBundleVersion": "9"}, f)
ok(updater.get_current_version(plist) == "2.3.4", "reads CFBundleShortVersionString")
ok(updater.get_current_version(os.path.join(TMP, "missing.plist")) == "2.0.0", "missing plist falls back to APP_VERSION")
with open(plist, "wb") as f:
    f.write(b"not a plist")
ok(updater.get_current_version(plist) == "2.0.0", "damaged plist falls back to APP_VERSION")
with open(plist, "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "weird"}, f)
ok(updater.get_current_version(plist) == "2.0.0", "unparseable plist version falls back")
ok(updater.get_current_version() == "2.0.0", "outside an .app bundle the fallback is used")
fake_app = os.path.join(TMP, "Fake.app", "Contents", "Resources")
os.makedirs(fake_app)
with open(os.path.join(TMP, "Fake.app", "Contents", "Info.plist"), "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "7.7.7"}, f)
real_file = updater.__file__
updater.__file__ = os.path.join(fake_app, "updater.py")
ok(updater.get_current_version() == "7.7.7", "auto-detects Contents/Info.plist when running inside an .app")
updater.__file__ = real_file

section("full pre-release version: Info.plist B2OVersion (macOS keeps CFBundleShortVersionString numeric)")
with open(plist, "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "2.0.0", "CFBundleVersion": "2.0.0", "B2OVersion": "2.0.0-alpha.4"}, f)
ok(updater.get_current_version(plist) == "2.0.0-alpha.4", "B2OVersion 2.0.0-alpha.4 wins over numeric CFBundleShortVersionString 2.0.0")
ok(updater.is_prerelease_version(updater.get_current_version(plist)), "the resolved B2OVersion counts as a pre-release build")
with open(plist, "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "2.0.0", "B2OVersion": "v2.0.0-alpha.4"}, f)
ok(updater.get_current_version(plist) == "2.0.0-alpha.4", "a leading v in B2OVersion is dropped")
for junk in ("", "banana", "2.x"):
    with open(plist, "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": "2.0.1", "B2OVersion": junk}, f)
    ok(updater.get_current_version(plist) == "2.0.1", f"unusable B2OVersion {junk!r} -> CFBundleShortVersionString")
with open(os.path.join(TMP, "Fake.app", "Contents", "Info.plist"), "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "2.0.0", "B2OVersion": "2.0.0-alpha.4"}, f)
updater.__file__ = os.path.join(fake_app, "updater.py")
ok(updater.get_current_version() == "2.0.0-alpha.4", "running inside an .app auto-detects B2OVersion")
updater.__file__ = real_file
bi_json = os.path.join(TMP, "build_info_ver.json")
with open(bi_json, "w") as f:
    json.dump({"version": "2.0.0-alpha.4", "channel": "alpha"}, f)
ok(updater.get_current_version(build_info_json=bi_json) == "2.0.0-alpha.4", "build_info.json version (Windows / Docker) keeps the pre-release tag")
with open(bi_json, "w") as f:
    json.dump({"version": "v2.0.0-alpha.4"}, f)
ok(updater.get_current_version(build_info_json=bi_json) == "2.0.0-alpha.4", "build_info.json: leading v dropped")
real_lr, real_bip = updater.platform_compat.linux_runtime, updater.platform_compat.build_info_path
old_env = os.environ.get("B2O_VERSION")
try:
    updater.platform_compat.linux_runtime = lambda: True
    updater.platform_compat.build_info_path = lambda: None
    os.environ["B2O_VERSION"] = "v2.0.0-alpha.4"
    ok(updater.get_current_version() == "2.0.0-alpha.4", "Docker without build_info.json falls back to the B2O_VERSION env var")
    updater.platform_compat.build_info_path = lambda: bi_json
    os.environ["B2O_VERSION"] = "9.9.9"
    ok(updater.get_current_version() == "2.0.0-alpha.4", "Docker: build_info.json version beats the B2O_VERSION env var")
    updater.platform_compat.build_info_path = lambda: None
    os.environ["B2O_VERSION"] = "nonsense"
    ok(updater.get_current_version() == updater.APP_VERSION, "Docker: unusable B2O_VERSION -> APP_VERSION")
finally:
    updater.platform_compat.linux_runtime, updater.platform_compat.build_info_path = real_lr, real_bip
    if old_env is None:
        os.environ.pop("B2O_VERSION", None)
    else:
        os.environ["B2O_VERSION"] = old_env

# ================================================================ URL safety
section("HTTPS-only URL validation")
v = updater.validate_https_url
ok(v("https://example.com/a.json") == "https://example.com/a.json", "https URL accepted")
for bad in ("http://example.com/a", "file:///etc/passwd", "ftp://example.com/a", "javascript:alert(1)", "//example.com/a", "example.com/a", "",
            "https://", "https://user:pw@example.com/a", "https://exa mple.com/", "https://example.com:99999/a", "https://example.com/\nx", "HTTP://EXAMPLE.COM"):
    ok(raises(updater.UpdateError, v, bad) is not None, f"rejects {bad!r}")
ok(v("HTTPS://Example.com/x") == "HTTPS://Example.com/x", "scheme check is case-insensitive")
for host in ("localhost", "127.0.0.1", "10.1.2.3", "192.168.1.9", "172.16.0.1", "169.254.1.1", "[::1]", "0.0.0.0", "2130706433", "0x7f.1", "127.1",
             "printer.local", "nas.lan", "x.internal", "[::ffff:127.0.0.1]", "[fe80::1]"):
    ok(updater.is_private_host(host.strip("[]") if host.startswith("[") else host) and raises(updater.UpdateError, v, f"https://{host}/a") is not None,
       f"private/local host refused: {host}")
ok(v("https://127.0.0.1/a", allow_private=True) and not updater.is_private_host("github.com") and not updater.is_private_host("8.8.8.8"),
   "allow_private opt-in; public hosts are not private")

section("redirect handler")
h = updater._SafeRedirect(False)
for bad in ("http://example.com/x", "file:///etc/passwd", "https://127.0.0.1/x", "https://localhost/x", "https://192.168.1.5/x", "https://user@example.com/x"):
    ok(raises(updater.UpdateError, h.redirect_request, urllib.request.Request("https://example.com/"), None, 302, "Found", {}, bad) is not None,
       f"redirect to {bad} refused")
req2 = h.redirect_request(urllib.request.Request("https://example.com/"), None, 302, "Found", {}, "https://objects.example.com/x")
ok(req2 is not None and req2.full_url == "https://objects.example.com/x", "redirect to another public https host allowed")
ok(updater._SafeRedirect(True).redirect_request(urllib.request.Request("https://127.0.0.1/"), None, 302, "Found", {}, "https://127.0.0.1/y") is not None,
   "a feed that lives on a private host may redirect within it")
ok(raises(updater.UpdateError, updater.open_url, "http://example.com/x", True) is not None, "open_url refuses http://")
ok(raises(updater.UpdateError, updater.open_url, "file:///etc/hosts", True) is not None, "open_url refuses file://")
opener = updater._opener(False)
ok(not opener.handle_open.get("http") and not opener.handle_open.get("file") and not opener.handle_open.get("ftp") and opener.handle_open.get("https"),
   "opener has no http/file/ftp handlers (https only)")
r = check("/redir-ok")
ok(r["status"] == "update_available", "same-host https redirect followed on a private (LAN) feed")
r = check("/redir-http")
ok(r["status"] == "error", "redirect to http:// is refused: " + r["message"])
r = check("/redir-file")
ok(r["status"] == "error", "redirect to file:// is refused: " + r["message"])
r = check("/redir-loop")
ok(r["status"] == "error", "redirect loop ends in a friendly error")

# ================================================================ feeds
section("custom updates.json")
r = check("/updates.json")
ok(r["status"] == "update_available" and r["latest_version"] == "2.1.0" and r["current_version"] == "2.0.0", "newer custom feed -> update_available")
ok(r["published_at"] == "2026-12-20T00:00:00Z" and r["release_page_url"].endswith("/releases/2.1.0") and r["min_macos_version"] == "12.3", "all custom fields extracted")
ok(r["sha256"] == PAYLOAD_SHA and r["download_url"].endswith(".dmg"), "sha256 normalized to lowercase; download_url kept")
ok("<script>alert(1)<" + "/script>" in r["release_notes"], "release notes are kept verbatim (escaping is the UI's job via textContent)")
ok(r["eligible"] is True and r["source"] == "custom" and r["feed_url"] == BASE + "/updates.json", "eligible + source + feed_url reported")
ok(check("/updates-same.json")["status"] == "up_to_date", "same version (v-prefixed) -> up_to_date")
ok(check("/updates-older.json")["status"] == "up_to_date", "older feed -> up_to_date")
ok(check("/updates-beta.json")["status"] == "update_available", "2.1.0-beta.1 offered to 2.0.0")
ok(check("/updates-beta.json", current="2.1.0")["status"] == "up_to_date", "2.1.0-beta.1 not offered to 2.1.0")
r = check("/updates-newmac.json")
ok(r["status"] == "update_available" and r["macos_compatible"] is False and "99.0" in r["message"], "min_macos_version above this Mac is flagged")
ok(updater.macos_compatible("12.3", "14.5") and not updater.macos_compatible("15.0", "14.5") and updater.macos_compatible("12.3", ""), "macos_compatible comparison (unknown Mac = compatible)")
r = check("/updates-nodl.json")
ok(r["status"] == "update_available" and r["download_url"] == "", "feed without a download_url still reports the release")
ok(check("/updates-badsha.json")["status"] == "error", "invalid sha256 in feed -> error")
ok(check("/updates-httpdl.json")["status"] == "error", "http:// download_url in feed -> error")
ok(check("/updates-badver.json")["status"] == "error", "unreadable version -> error")
ok(check("/wrongshape")["status"] == "error" and check("/notjson")["status"] == "error", "wrong-shape / non-JSON feeds -> error")

section("GitHub Releases API")
r = check("/gh/latest")
ok(r["status"] == "update_available" and r["latest_version"] == "2.1.0" and r["source"] == "github", "tag v2.1.0 -> 2.1.0 update_available")
ok(r["download_url"].endswith("Browser2ONVIF-2.1.0-macOS.dmg") and r["sha256"] == PAYLOAD_SHA, ".dmg asset found; .dmg.sha256 asset fetched and parsed")
ok(r["release_page_url"].endswith("/releases/tag/v2.1.0") and r["release_notes"].startswith("## Notes") and r["published_at"] == "2026-12-20T12:00:00Z", "html_url, body, published_at extracted")
r = check("/gh/nodmg")
ok(r["status"] == "update_available" and r["download_url"] == "" and r["sha256"] is None, "release without a .dmg asset: page only")
r = check("/gh/nosha")
ok(r["status"] == "update_available" and r["download_url"] and r["sha256"] is None, "release without a checksum asset: unverified download")
r = check("/gh/missingsha")
ok(r["status"] == "error" and "No public releases" not in r["message"], "advertised checksum asset that 404s is an error, not 'no releases': " + r["message"])
ok(check("/gh/missingsha")["status"] == "error", "advertised checksum asset that cannot be fetched -> error (never silently unverified)")
r = check("/gh/list")
ok(r["status"] == "update_available" and r["latest_version"] == "2.1.0" and r["release_notes"] == "listed", "a /releases list skips prereleases")
ok(check("/gh/emptylist")["status"] == "no_releases", "empty release list -> no_releases")
r = check("/gh/list", "2.1.0-beta.1")
ok(r["status"] == "update_available" and r["latest_version"] == "3.0.0-rc.1", "a pre-release build sees newer pre-releases in a /releases list")
r = check("/gh/prelist", "2.0.0-alpha.2")
ok(r["status"] == "update_available" and r["latest_version"] == "2.0.0-alpha.3" and r["download_url"].endswith("alpha.3-alpha-macOS.dmg") if not updater.platform_compat.is_windows() else True, "alpha build picks the highest pre-release (not list order), drafts ignored")
ok(check("/gh/prelist", "2.0.0-alpha.3")["status"] == "up_to_date", "alpha.3 is up to date against alpha.3")
ok(check("/gh/prelist", "2.0.0")["status"] == "no_releases", "a stable build never gets offered pre-releases")
ok(updater.is_prerelease_version("2.0.0-alpha.3") and not updater.is_prerelease_version("2.0.0") and not updater.is_prerelease_version("x"), "is_prerelease_version")
seen = []
real_get2 = updater.fetch_json
updater.fetch_json = lambda url, allow_private=False: (seen.append(url), [])[1]
updater.check_for_update("", "2.0.0-alpha.2"); updater.check_for_update("", "2.0.0")
ok(seen == [updater.PRERELEASE_FEED_URL, updater.DEFAULT_FEED_URL], "default feed: pre-release builds read /releases, stable builds /releases/latest")
updater.fetch_json = real_get2

section("B2OVersion 2.0.0-alpha.4 build follows pre-releases end to end")
alpha_plist = os.path.join(TMP, "Alpha4.plist")
with open(alpha_plist, "wb") as f:
    plistlib.dump({"CFBundleShortVersionString": "2.0.0", "CFBundleVersion": "2.0.0", "B2OVersion": "2.0.0-alpha.4"}, f)
real_gcv = updater.get_current_version
updater.get_current_version = lambda info_plist=None, build_info_json=None: real_gcv(alpha_plist)
gh = "https://github.com/funnelcloudservices/browser2onvif/releases/tag/"
def rel(v, pre=True):
    return {"tag_name": "v" + v, "prerelease": pre, "draft": False, "body": v, "html_url": gh + "v" + v, "assets": []}
feeds = {"list": []}
seen = []
updater.fetch_json = lambda url, allow_private=False: (seen.append(url), feeds["list"])[1]
try:
    feeds["list"] = [rel("2.0.0-alpha.3"), rel("2.0.0-alpha.5"), rel("2.0.0-alpha.4")]
    r = updater.check_for_update("")
    ok(r["current_version"] == "2.0.0-alpha.4", "check_for_update reports the full B2OVersion as current_version (not plain 2.0.0)")
    ok(seen and seen[0] == updater.PRERELEASE_FEED_URL, "a B2OVersion pre-release build queries the full /releases list")
    ok(r["status"] == "update_available" and r["latest_version"] == "2.0.0-alpha.5", "2.0.0-alpha.4 sees 2.0.0-alpha.5 as an update")
    feeds["list"] = [rel("2.0.0-alpha.3"), rel("2.0.0-alpha.4")]
    ok(updater.check_for_update("")["status"] == "up_to_date", "2.0.0-alpha.4 is up to date against 2.0.0-alpha.4")
    feeds["list"] = [rel("2.0.0-alpha.4"), rel("2.0.0", pre=False)]
    r = updater.check_for_update("")
    ok(r["status"] == "update_available" and r["latest_version"] == "2.0.0", "2.0.0-alpha.4 sees the stable 2.0.0 as an update")
    ok(updater.is_newer_version("2.0.0-alpha.5", "2.0.0-alpha.4") and updater.is_newer_version("2.0.0", "2.0.0-alpha.4")
       and not updater.is_newer_version("2.0.0-alpha.4", "2.0.0-alpha.4") and not updater.is_newer_version("2.0.0-alpha.3", "2.0.0-alpha.4"), "alpha.4 ordering")
finally:
    updater.fetch_json = real_get2
    updater.get_current_version = real_gcv
r = check("/gh/ratelimit")
ok(r["status"] == "error" and "limiting" in r["message"], "rate limit -> friendly message")
section("private repo / nothing published (404)")
r = check("/gh/404")
ok(r["status"] == "no_releases" and "No public releases published yet" in r["message"], "404 -> 'No public releases published yet'")
ok("404" not in r["message"] and "Traceback" not in r["message"] and "HTTP" not in r["message"], "no scary error text")
ok(updater.DEFAULT_FEED_URL == "https://api.github.com/repos/funnelcloudservices/browser2onvif/releases/latest", "default feed is the repo's GitHub Releases API")
real_get = updater.fetch_json
updater.fetch_json = lambda url, allow_private=False: (_ for _ in ()).throw(updater.NoReleasesError(updater.NO_RELEASES_MESSAGE))
r = updater.check_for_update("", "2.0.0")
ok(r["status"] == "no_releases" and r["feed_url"] == updater.DEFAULT_FEED_URL, "empty feed setting uses the default feed (private repo -> friendly message)")
updater.fetch_json = real_get

section("network hardening")
ok(updater.MAX_FEED_BYTES == 512 * 1024 and updater.MAX_SHA_BYTES == 16 * 1024 and updater.NETWORK_TIMEOUT == 10, "limits: 512 KB feed, 16 KB checksum, 10 s timeout")
r = check("/huge.json")
ok(r["status"] == "error" and "larger" in r["message"], "feed over 512 KB refused (Content-Length)")
r = check("/huge-nolen.json")
ok(r["status"] == "error" and "larger" in r["message"], "feed over 512 KB refused (no Content-Length)")
ok(raises(updater.UpdateError, updater.fetch_sha256, BASE + "/bigsha", True) is not None, "checksum file over 16 KB refused")
ok(updater.fetch_sha256(BASE + "/dl/Browser2ONVIF-2.1.0-macOS.dmg.sha256", True) == PAYLOAD_SHA, "checksum file parsed ('<hex>  name' format)")
state["seen_ua"].clear()
check("/updates.json")
ok(state["seen_ua"] and state["seen_ua"][0] == "Browser2ONVIF/2.0.0 (macOS)", "User-Agent: Browser2ONVIF/<version> (macOS) -> " + str(state["seen_ua"][:1]))
real_timeout = updater.NETWORK_TIMEOUT
updater.NETWORK_TIMEOUT = 0.6
t0 = time.time(); r = check("/hang"); took = time.time() - t0
updater.NETWORK_TIMEOUT = real_timeout
ok(r["status"] == "error" and took < 2.2, f"slow server times out quickly ({took:.1f}s): {r['message']}")
r = updater.check_for_update(BASE_B + "/updates.json", "2.0.0")
ok(r["status"] == "error" and "certificate" in r["message"].lower(), "untrusted TLS certificate is rejected: " + r["message"])
dead = socket.socket(); dead.bind(("127.0.0.1", 0)); dport = dead.getsockname()[1]; dead.close()
r = updater.check_for_update(f"https://127.0.0.1:{dport}/x.json", "2.0.0")
ok(r["status"] == "error" and "Could not reach" in r["message"], "connection refused -> friendly offline message")
ok(updater.check_for_update("http://example.com/updates.json", "2.0.0")["status"] == "error", "http:// feed URL refused outright")
ok(updater.check_for_update("file:///etc/passwd", "2.0.0")["status"] == "error", "file:// feed URL refused outright")
ok("Traceback" not in updater.check_for_update("https://", "2.0.0")["message"], "garbage URL gives a clean error")

# ================================================================ licence hook
section("1-year updates licence hook")
e = updater.is_eligible_for_update
ok(e("2026-12-20T00:00:00Z") is True and e("2026-12-20T00:00:00Z", None) is True and e("anything", "") is True, "no updates_until -> always eligible")
ok(e("2026-12-20T00:00:00Z", "2027-01-01") is True, "published before updates_until -> eligible")
ok(e("2027-01-02T00:00:00Z", "2027-01-01") is False, "published after updates_until -> not eligible")
ok(e("2027-01-01T20:00:00Z", "2027-01-01") is True, "a bare updates_until date covers that whole day")
ok(e("2027-01-01T20:00:00Z", "2027-01-01T10:00:00Z") is False, "full timestamps compare precisely")
ok(e("2027-01-01T10:00:00+00:00", "2027-01-01T10:00:00Z") is True, "equal instant is eligible; +00:00 offsets parsed")
ok(e("2027-01-01", "2026-12-31") is False and e("2026-12-31", "2026-12-31") is True, "plain-date published_at")
ok(e("", "2027-01-01") is True and e("garbage", "2027-01-01") is True, "unreadable published_at never locks anyone out")
r = check("/updates-mac.json", updates_until="2027-01-01")
ok(r["status"] == "update_available" and r["eligible"] is False and "update period" in r["message"], "check_for_update reports eligible=False")
ok(check("/updates.json", updates_until="2027-01-01")["eligible"] is True, "check_for_update eligible=True within the window")

# ================================================================ settings + throttle
section("settings & daily throttle")
cfg = {"cameras": [{"id": "x", "name": "Cam", "url": "https://a"}], "start_on_open": True}
s0 = updater.settings_from_config(cfg)
ok(s0 == {"auto_check_updates": True, "last_update_check": 0.0, "skipped_version": "", "update_feed_url": "", "include_prereleases": False}, "defaults: auto on, never checked, nothing skipped, no custom feed")
vals = updater.clean_settings({"auto_check_updates": False, "skipped_version": "v2.1.0", "update_feed_url": " https://example.com/u.json ", "cameras": [], "ip": "1.1.1.1"})
ok(vals == {"auto_check_updates": False, "skipped_version": "2.1.0", "update_feed_url": "https://example.com/u.json"}, "clean_settings normalizes and ignores unrelated keys")
for bad in ({"auto_check_updates": "yes"}, {"update_feed_url": "http://example.com/u.json"}, {"update_feed_url": "file:///x"}, {"skipped_version": "banana"}, {"update_feed_url": "https://u:p@example.com/"}):
    ok(raises(ValueError, updater.clean_settings, bad) is not None, f"clean_settings rejects {bad}")
before = json.dumps(cfg["cameras"])
updater.apply_settings(cfg, {**vals, "last_update_check": 1234.5})
ok(cfg["auto_check_updates"] is False and cfg["skipped_version"] == "2.1.0" and cfg["last_update_check"] == 1234.5 and json.dumps(cfg["cameras"]) == before and cfg["start_on_open"] is True,
   "apply_settings only touches the four update keys")
sa = updater.should_auto_check
NOW = 1_800_000_000.0
ok(sa({}, NOW) is True and sa({"auto_check_updates": True, "last_update_check": 0}, NOW) is True, "never checked -> due")
ok(sa({"last_update_check": NOW - 3600}, NOW) is False, "1 hour ago -> not due")
ok(updater.CHECK_INTERVAL_SECONDS == 12 * 3600, "automatic checks every 12 hours")
ok(sa({"last_update_check": NOW - 43199}, NOW) is False and sa({"last_update_check": NOW - 43200}, NOW) is True, "exactly 12 h -> due, one second less -> not")
ok(sa({"auto_check_updates": False, "last_update_check": 0}, NOW) is False, "auto_check_updates off -> never due")
ok(sa({"last_update_check": NOW - 100}, NOW, interval_seconds=60) is True, "custom interval honoured")
ok(sa({"last_update_check": NOW + 9999}, NOW) is True, "a last-check time in the future (clock change) does not block checks forever")
ok(sa({"last_update_check": "garbage"}, NOW) is True, "garbage last_update_check treated as never")
ok(sa({"last_update_check": time.time() - 100}) is False, "now defaults to the real clock")

# ================================================================ download + verify
section("download & SHA-256 verification")
dest = os.path.join(TMP, "dl1")
progress = []
info = updater.download_and_verify_update(BASE + "/dl/Browser2ONVIF-2.1.0-macOS.dmg", PAYLOAD_SHA.upper(), dest, lambda d, t: progress.append((d, t)), allow_private=True)
ok(info["verified"] is True and info["sha256"] == PAYLOAD_SHA and info["size"] == len(PAYLOAD), "verified download returns {path, sha256, verified, size}")
ok(info["path"] == os.path.join(dest, "Browser2ONVIF-2.1.0-macOS.dmg") and open(info["path"], "rb").read() == PAYLOAD, "file renamed into place with the right bytes")
ok(not any(f.endswith(".part") for f in os.listdir(dest)), "no .part file left behind")
ok(len(progress) > 3 and progress[0][0] == 0 and progress[-1] == (len(PAYLOAD), len(PAYLOAD)) and [p[0] for p in progress] == sorted(p[0] for p in progress), "progress callback: bytes/total, monotonic, ends at 100%")
ok(oct(os.stat(info["path"]).st_mode & 0o777) in ("0o600", "0o644"), "downloaded file is not world-writable")
# mismatch
dest2 = os.path.join(TMP, "dl2")
err = raises(updater.VerificationError, updater.download_and_verify_update, BASE + "/dl/Bad-2.1.0.dmg", "0" * 64, dest2, None, allow_private=True)
ok(err is not None and "does not match" in str(err), "mismatch raises VerificationError with a clear message")
ok(os.listdir(dest2) == [], "mismatch: .part deleted and no .dmg created")
ok(isinstance(err, updater.UpdateError), "VerificationError is an UpdateError")
# no checksum
info = updater.download_and_verify_update(BASE + "/dl/NoSum.dmg", None, dest2, allow_private=True)
ok(info["verified"] is False and info["sha256"] == PAYLOAD_SHA and os.path.isfile(info["path"]), "no expected checksum -> downloaded, verified=False, sha still reported")
# bad expected sha
ok(raises(updater.UpdateError, updater.download_and_verify_update, BASE + "/dl/X.dmg", "zzz", dest2, None, allow_private=True) is not None and "X.dmg" not in os.listdir(dest2), "malformed expected sha refused before downloading")
# filename sanitising
ok(updater.sanitize_filename("https://h/a/b/../Evil%20Name;rm -rf.dmg") == "Evil_Name_rm_-rf.dmg", "sanitize: spaces, ;, traversal -> safe name: " + updater.sanitize_filename("https://h/a/b/../Evil%20Name;rm -rf.dmg"))
ok(updater.sanitize_filename("https://h/dl/") == "Browser2ONVIF-update.dmg" and updater.sanitize_filename("https://h/x/app.pkg") == "app.pkg.dmg" and updater.sanitize_filename("https://h/..%2F..%2Fetc%2Fpasswd") == "passwd.dmg", "sanitize: fallback name, forced .dmg, no path components")
ok(updater.sanitize_filename("https://h/.hidden.DMG") == "hidden.dmg" and updater.sanitize_filename("https://h/a.dmg?x=1#f") == "a.dmg", "sanitize: no leading dot, query/fragment dropped")
info = updater.download_and_verify_update(BASE + "/dl/..%2F..%2Fescape.dmg", None, dest2, allow_private=True)
ok(os.path.dirname(info["path"]) == dest2 and os.path.basename(info["path"]) == "escape.dmg", "path-traversal in the URL cannot escape dest_dir")
# truncated / empty / oversize
ok(raises(updater.UpdateError, updater.download_and_verify_update, BASE + "/dl/short.dmg", None, dest2, None, allow_private=True) is not None and not [f for f in os.listdir(dest2) if "short" in f], "truncated download fails and leaves nothing")
ok(raises(updater.UpdateError, updater.download_and_verify_update, BASE + "/dl/empty.dmg", None, dest2, None, allow_private=True) is not None and not [f for f in os.listdir(dest2) if "empty" in f], "empty download refused")
ok(raises(updater.UpdateError, updater.download_and_verify_update, BASE + "/dl/big.dmg", None, dest2, None, max_bytes=1000, allow_private=True) is not None and not [f for f in os.listdir(dest2) if "big" in f], "oversize download refused (cap) and cleaned up")
# stale .part symlink is never followed
victim = os.path.join(TMP, "victim.txt"); open(victim, "w").write("keep me")
os.symlink(victim, os.path.join(dest2, "linked.dmg.part"))
updater.download_and_verify_update(BASE + "/dl/linked.dmg", None, dest2, allow_private=True)
ok(open(victim).read() == "keep me", "a pre-planted .part symlink is replaced, never written through")
# https only / private refused for downloads
ok(raises(updater.UpdateError, updater.download_and_verify_update, "http://example.com/a.dmg", None, dest2) is not None, "download over http:// refused")
ok(raises(updater.UpdateError, updater.download_and_verify_update, BASE + "/dl/a.dmg", None, dest2) is not None, "download from a private/local host refused when the feed is public (allow_private=False)")
# default destination
os.makedirs(os.path.join(TMP, "Downloads"), exist_ok=True)
ok(updater.default_download_dir() == os.path.join(TMP, "Downloads"), "default destination is ~/Downloads")

# ================================================================ HTTP API
section("/api/updates/* endpoints")
from http.server import ThreadingHTTPServer  # noqa: E402


class FakeRuntime:
    def __init__(self, spec, log):
        self.state = "stopped"


camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
opened = []
ui_server.Controller._launch_open = staticmethod(lambda target: opened.append(target))
ctl = ui_server.Controller()
ctl.add_camera({"name": "Weather Radar", "url": "https://radar.example.com"})
CAMS_BEFORE = json.dumps(json.load(open(app_core.config_path()))["cameras"], sort_keys=True)
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
httpd.daemon_threads = True
ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{httpd.server_address[1]}"


def api(method, path, body=None, auth=True, headers=None):
    rq = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth:
        rq.add_header("X-Auth-Token", "tok")
    if body is not None:
        rq.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        rq.add_header(k, v)
    try:
        with urllib.request.urlopen(rq, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw or b"{}")
        except ValueError:
            return error.code, {}


routes = [("GET", "/api/updates/status"), ("POST", "/api/updates/check"), ("POST", "/api/updates/settings"), ("POST", "/api/updates/download"), ("POST", "/api/updates/open")]
for method, path in routes:
    ok(api(method, path, {} if method == "POST" else None, auth=False)[0] == 401, f"{method} {path} needs the token")
    ok(api(method, path, {} if method == "POST" else None, headers={"Origin": "http://evil.example"})[0] == 403, f"{method} {path} refuses a foreign Origin")
    ok(api(method, path, {} if method == "POST" else None, headers={"Host": "evil.example:80"})[0] == 403, f"{method} {path} refuses a foreign Host (DNS rebinding)")
code, st = api("GET", "/api/updates/status")
ok(code == 200 and st["current_version"] == "2.0.0" and st["auto_check_updates"] is True and st["last_update_check"] == 0 and st["skipped_version"] == "" and st["update_feed_url"] == "", "status: version + defaults")
ok(st["latest"] is None and st["download"] == {"state": "idle"}, "status: nothing cached, download idle")
ok(api("POST", "/api/updates/download", {})[0] == 409, "download before any check -> 409")
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "open dmg before any download -> 409")
ok(api("POST", "/api/updates/open", {"target": "bogus"})[0] == 400, "open with an unknown target -> 400")
for bad in ({"update_feed_url": "http://example.com/u.json"}, {"update_feed_url": "file:///x"}, {"auto_check_updates": "yes"}, {"skipped_version": "x"}):
    ok(api("POST", "/api/updates/settings", bad)[0] == 400, f"settings rejects {bad}")
code, st = api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates.json", "auto_check_updates": False})
ok(code == 200 and st["update_feed_url"] == BASE + "/updates.json" and st["auto_check_updates"] is False, "settings saved and echoed")
saved = json.load(open(app_core.config_path()))
ok(saved["update_feed_url"] == BASE + "/updates.json" and saved["auto_check_updates"] is False, "settings persisted as top-level keys in the settings file")
api("POST", "/api/updates/settings", {"auto_check_updates": True})
t0 = time.time()
code, res = api("POST", "/api/updates/check")
ok(code == 200 and res["status"] == "update_available" and res["latest_version"] == "2.1.0" and res["skipped"] is False, "POST check -> update_available (live HTTPS feed)")
saved = json.load(open(app_core.config_path()))
ok("last_update_check" not in saved and t0 - 2 <= ctl.last_update_check <= time.time() + 2, "check stamps last_update_check in memory only (a check never writes the settings file)")
ok(json.dumps(saved["cameras"], sort_keys=True) == CAMS_BEFORE and set(saved) <= {"cameras", "start_on_open", "open_at_login", "update_feed_url", "auto_check_updates", "skipped_version", "include_prereleases"},
   "camera entries untouched; only update keys added to the settings file: " + str(sorted(saved)))
code, st = api("GET", "/api/updates/status")
ok(st["latest"]["status"] == "update_available" and st["latest"]["latest_version"] == "2.1.0" and st["last_update_check"] == ctl.last_update_check, "status returns the cached result")
ok(ctl.auto_check_updates() is None, "auto-check is throttled right after a check (12 h)")
# skip
code, st = api("POST", "/api/updates/settings", {"skipped_version": "v2.1.0"})
ok(code == 200 and st["skipped_version"] == "2.1.0" and st["latest"]["skipped"] is True, "skip version saved; cached result flagged skipped")
code, res = api("POST", "/api/updates/check")
ok(res["status"] == "update_available" and res["skipped"] is True, "a skipped version is still reported but flagged skipped")
api("POST", "/api/updates/settings", {"skipped_version": ""})
ok(api("GET", "/api/updates/status")[1]["latest"]["skipped"] is False, "clearing skipped_version un-skips")
# download -> verified
code, d = api("POST", "/api/updates/download", {})
ok(code == 200 and d["state"] in ("downloading", "done"), "POST download starts a background download")
for _ in range(100):
    st = api("GET", "/api/updates/status")[1]
    if st["download"]["state"] != "downloading":
        break
    time.sleep(0.1)
dl = st["download"]
ok(dl["state"] == "done" and dl["verified"] is True and dl["sha256"] == PAYLOAD_SHA and dl["percent"] == 100, "download finished and SHA-256 verified")
DL_PATH = os.path.join(TMP, "Downloads", "Browser2ONVIF-2.1.0-macOS.dmg")
ok(dl["path"] == DL_PATH and open(DL_PATH, "rb").read() == PAYLOAD, "saved into ~/Downloads")
ok(api("POST", "/api/updates/download", {})[1]["state"] == "done", "download again returns the finished state (no re-download)")
# open
code, res = api("POST", "/api/updates/open", {"target": "dmg"})
ok(code == 200 and opened == [DL_PATH] and res["verified"] is True, "open dmg launches exactly the verified file")
ok(api("POST", "/api/updates/open", {"target": "dmg", "path": "/etc/passwd"})[0] == 400, "open refuses a path that is not the downloaded file")
ok(api("POST", "/api/updates/open", {"target": "dmg", "path": DL_PATH})[0] == 200, "open accepts the matching path")
n_opened = len(opened)
with open(DL_PATH, "ab") as f:
    f.write(b"tampered")
code, res = api("POST", "/api/updates/open", {"target": "dmg"})
ok(code == 409 and len(opened) == n_opened and "changed" in res["error"], "a file modified after verification is refused")
os.unlink(DL_PATH)
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "a deleted file is refused")
real_dl_state = dict(ctl.update_download)
os.makedirs(os.path.join(TMP, "elsewhere"), exist_ok=True)
other = os.path.join(TMP, "elsewhere", "x.dmg"); open(other, "wb").write(b"x")
ctl.update_download = {**real_dl_state, "path": other, "sha256": hashlib.sha256(b"x").hexdigest()}
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "a .dmg outside ~/Downloads is refused")
os.symlink(other, os.path.join(TMP, "Downloads", "link.dmg"))
ctl.update_download = {**real_dl_state, "path": os.path.join(TMP, "Downloads", "link.dmg"), "sha256": hashlib.sha256(b"x").hexdigest()}
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "a symlink in ~/Downloads is refused")
ctl.update_download = {**real_dl_state, "path": os.path.join(TMP, "Downloads", "notes.txt")}
open(os.path.join(TMP, "Downloads", "notes.txt"), "w").write("x")
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "a non-.dmg file is refused")
ctl.update_download = {"state": "idle"}
ok(len(opened) == n_opened, "none of the refused opens launched anything")
code, res = api("POST", "/api/updates/open", {"target": "release_page"})
ok(code == 200 and opened[-1] == BASE + "/releases/2.1.0", "open release_page opens the https release page from the check")
ctl.update_result = {**ctl.update_result, "release_page_url": "http://evil.example/x"}
ok(api("POST", "/api/updates/open", {"target": "release_page"})[0] == 409 and opened[-1] == BASE + "/releases/2.1.0", "a non-https release page is never opened")
ctl.update_result = {**ctl.update_result, "release_page_url": ""}
ok(api("POST", "/api/updates/open", {"target": "release_page"})[0] == 409, "no release page -> 409")
ok(api("POST", "/api/updates/open", {"target": "release_page", "url": "https://evil.example"})[0] == 409 and "evil.example" not in " ".join(opened), "request-supplied URLs are ignored")
# download failure paths
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates-wrongsha.json"})
api("POST", "/api/updates/check")
api("POST", "/api/updates/download", {})
for _ in range(100):
    st = api("GET", "/api/updates/status")[1]
    if st["download"]["state"] != "downloading":
        break
    time.sleep(0.1)
ok(st["download"]["state"] == "error" and st["download"].get("verification_failed") is True and "does not match" in st["download"]["message"], "checksum mismatch via the API -> error state with a clear message")
ok(not any(f.endswith(".part") or f == "Browser2ONVIF-2.1.0-macOS.dmg" for f in os.listdir(os.path.join(TMP, "Downloads"))), "mismatch leaves no .part and no .dmg in ~/Downloads")
ok(api("POST", "/api/updates/open", {"target": "dmg"})[0] == 409, "a failed download cannot be opened")
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates-nosha.json"})
api("POST", "/api/updates/check")
api("POST", "/api/updates/download", {})
for _ in range(100):
    st = api("GET", "/api/updates/status")[1]
    if st["download"]["state"] != "downloading":
        break
    time.sleep(0.1)
ok(st["download"]["state"] == "done" and st["download"]["verified"] is False, "feed without a checksum: downloads, flagged unverified")
os.unlink(os.path.join(TMP, "Downloads", "Browser2ONVIF-2.1.0-macOS.dmg"))
ctl.update_download = {"state": "idle"}
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates-newmac.json"})
api("POST", "/api/updates/check")
ok(api("POST", "/api/updates/download", {})[0] == 409, "download refused when the release needs a newer macOS")
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates-nodl.json"})
api("POST", "/api/updates/check")
ok(api("POST", "/api/updates/download", {})[0] == 409, "download refused when the release has no installer")
ctl.config["updates_until"] = "2026-01-01"
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates.json"})
res = api("POST", "/api/updates/check")[1]
ok(res["eligible"] is False and api("POST", "/api/updates/download", {})[0] == 409, "licence hook: ineligible release cannot be downloaded")
del ctl.config["updates_until"]
# no releases / errors
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/gh/404"})
code, res = api("POST", "/api/updates/check")
ok(code == 200 and res["status"] == "no_releases" and "No public releases published yet" in res["message"], "404 feed -> no_releases with the friendly message (HTTP 200)")
before_stamp = ctl.last_update_check
api("POST", "/api/updates/settings", {"update_feed_url": f"https://127.0.0.1:{dport}/nothing"})
code, res = api("POST", "/api/updates/check")
ok(code == 200 and res["status"] == "error" and res["message"], "unreachable feed -> status error (HTTP 200, clean message)")
ok(ctl.last_update_check == before_stamp and "last_update_check" not in json.load(open(app_core.config_path())), "a failed check does not count as a check (offline Macs retry later)")
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates-same.json"})
ok(api("POST", "/api/updates/check")[1]["status"] == "up_to_date", "up_to_date via the API")
ok(api("POST", "/api/updates/settings", {"update_feed_url": ""})[1]["update_feed_url"] == "" and api("GET", "/api/updates/status")[1]["latest"] is None, "clearing the custom feed URL resets to default and drops the stale result")

section("background auto-check")
api("POST", "/api/updates/settings", {"update_feed_url": BASE + "/updates.json", "auto_check_updates": True})
ctl.update_scheduler.next_due = 0
stop = threading.Event()
th = threading.Thread(target=ctl.update_loop, args=(stop, 0.0, 3600.0), daemon=True)
t0 = time.time(); th.start()
for _ in range(100):
    if ctl.update_result and ctl.update_result["status"] == "update_available" and ctl.update_result["checked_at"] >= t0:
        break
    time.sleep(0.1)
ok(ctl.update_result and ctl.update_result["status"] == "update_available" and ctl.update_result["checked_at"] >= t0, "update_loop performs the due check in the background")
stop.set(); th.join(3)
ok(not th.is_alive(), "update_loop exits when stopped")
api("POST", "/api/updates/settings", {"auto_check_updates": False})
ctl.update_scheduler.next_due = 0
ctl.update_result = None
ok(ctl.auto_check_updates() is None and ctl.update_result is None, "auto-check disabled -> nothing happens")
api("POST", "/api/updates/settings", {"auto_check_updates": True})
ctl.update_scheduler.next_due = time.monotonic() - 1
ok(ctl.auto_check_updates()["status"] == "update_available", "auto-check runs when the scheduler says it is due")
ok(ctl.auto_check_updates() is None and ctl.update_scheduler.next_due > time.monotonic() + 12 * 3600 - 60, "next automatic check is 12 h later")
real_check = updater.check_for_update
updater.check_for_update = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
stop = threading.Event(); ctl.update_scheduler.next_due = 0
th = threading.Thread(target=ctl.update_loop, args=(stop, 0.0, 3600.0), daemon=True); th.start(); time.sleep(0.5)
ok(th.is_alive(), "update_loop survives an unexpected exception")
stop.set(); th.join(3); updater.check_for_update = real_check
src = open(os.path.join(ROOT, "ui_server.py")).read()
ok("target=controller.update_loop" in src and "daemon=True" in src.split("target=controller.update_loop")[1].split("\n")[0], "main() starts the update loop as a daemon thread (never blocks startup)")
httpd.shutdown()

# ================================================================ static: native menu, UI, build
section("macOS menu, UI and build wiring")
mm = open(os.path.join(ROOT, "macos_shell", "main.m"), encoding="utf-8").read()
lines = mm.splitlines()
about = next(i for i, l in enumerate(lines) if '@"About Browser2ONVIF"' in l)
ok('Check for Updates' in lines[about + 1] and "@selector(checkForUpdates:)" in lines[about + 1] and ".target = self" in lines[about + 1], "main.m: 'Check for Updates…' sits directly below About Browser2ONVIF")
ok("- (void)checkForUpdates:(id)sender" in mm and "window.triggerCheckForUpdates && window.triggerCheckForUpdates()" in mm and "evaluateJavaScript" in mm, "main.m: handler evaluates window.triggerCheckForUpdates in the WKWebView")
ok(lines[about + 1].count("Check for Updates") == 1 and mm.count("checkForUpdates:") == 2, "main.m: exactly one menu item (selector) and one implementation")
body = mm.split("- (void)checkForUpdates:(id)sender {")[1].split("\n}\n")[0]
ok("completionHandler:nil" in body and "showMainWindow" in body, "main.m: handler brings the window forward and passes a nil completion handler")
added = lines[about + 1] + body
ok(all(added.count(o) == added.count(c) for o, c in ("{}", "[]", "()")) or added.count("{") == added.count("}") + 1, "main.m: the added Objective-C is bracket-balanced")
sh = open(os.path.join(ROOT, "build_app.sh")).read()
pyfiles = re.search(r"PY_FILES=\(([^)]*)\)", sh).group(1).split()
ok("updater.py" in pyfiles and "ui_server.py" in pyfiles and subprocess.run(["bash", "-n", os.path.join(ROOT, "build_app.sh")]).returncode == 0, "build_app.sh bundles updater.py (and still passes bash -n)")
ok(all(os.path.isfile(os.path.join(ROOT, f)) for f in pyfiles), "every PY_FILES entry exists")
html = open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8").read()
js = open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()
css = open(os.path.join(ROOT, "ui", "styles.css"), encoding="utf-8").read()
for ident in ("updCheck", "autoCheckUpdates", "updFeedUrl", "updFeedDetails", "updVersion", "updLastChecked", "updStatus", "updateBanner", "updateModal", "updateNotes",
              "updateDownload", "updateOpen", "updatePage", "updateSkip", "updateProgressBar", "updateVerified", "updVersions"):
    ok(f'id="{ident}"' in html, f"index.html has #{ident}")
ok("Software Updates" in html and "Check automatically every day" in html and "Custom Update Feed URL (HTTPS)" in html and "<details" in html, "Settings -> Software Updates card text, collapsible feed URL")
ok("Download &amp; Verify (.dmg)" in html and "Skip This Version" in html and "Open Downloaded DMG" in html and "View Release Page" in html, "modal buttons present")
ok("window.triggerCheckForUpdates = function" in js, "app.js exposes window.triggerCheckForUpdates")
upd_js = js.split("// ---------- software updates ----------")[1].split("// ---------- state sync ----------")[0]
ok(len(upd_js) > 3000 and not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function", upd_js), "update UI code never uses innerHTML / insertAdjacentHTML / eval")
ok("$('#updateNotes').textContent" in upd_js and "$('#updVersions').textContent = vlabel(l.current_version) + ' \\u2192 '" in upd_js, "release notes and the v2.0.0 -> v2.1.0 line are set with textContent")
ok("/api/updates/status" in js and "/api/updates/check" in js and "/api/updates/settings" in js and "/api/updates/download" in js and "/api/updates/open" in js, "app.js calls all five /api/updates routes")
ok(".update-banner" in css and ".update-card" in css and ".progress-bar" in css, "styles.css: update styles added")
upd_css = css.split("/* ---------- Software updates ---------- */")[1]
ok(not re.search(r":\s*#[0-9a-fA-F]{3,8}\b", upd_css), "update styles use theme variables only (work in dark and light)")
ok(subprocess.run(["node", "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True).returncode == 0 if subprocess.run(["which", "node"], capture_output=True).returncode == 0 else True, "app.js passes node --check")


# ================================================================ hands-free self-update (macOS .app swap / Windows silent Setup / Docker)
section("self-update: .app bundle detection and plan")
SU = tempfile.mkdtemp(prefix="b2o-su-")
fake_app = os.path.join(SU, "Apps", "Browser2ONVIF.app")
os.makedirs(os.path.join(fake_app, "Contents", "Resources"))
plistlib.dump({"CFBundleIdentifier": "com.example.b2o"}, open(os.path.join(fake_app, "Contents", "Info.plist"), "wb"))
open(os.path.join(fake_app, "Contents", "Resources", "updater.py"), "w").write("x")
real_app = os.path.realpath(fake_app)
ok(updater.find_app_bundle(os.path.join(fake_app, "Contents", "Resources", "updater.py")) == real_app, "find_app_bundle: walks up from Resources/updater.py to the .app")
ok(updater.find_app_bundle(os.path.join(SU, "Apps")) is None, "find_app_bundle: a folder that is not inside an .app -> None")
ok(updater.find_app_bundle(os.path.join(ROOT, "updater.py")) is None, "find_app_bundle: a dev checkout -> None")
plan = updater.self_update_plan(bundle=fake_app, platform="darwin")
ok(plan["mode"] == "auto" and plan["target"] == real_app, "plan: writable installed .app on macOS -> auto, target is the real path")
plan = updater.self_update_plan(platform="darwin", find=lambda: None)
ok(plan["mode"] == "manual" and plan["target"] is None and "development" in plan["reason"], "plan: dev checkout (no .app) -> manual with a clear reason")
plan = updater.self_update_plan(bundle="/Volumes/Browser2ONVIF/Browser2ONVIF.app", platform="darwin")
ok(plan["mode"] == "manual" and "disk image" in plan["reason"], "plan: running from a mounted disk image -> manual")
ok(updater.self_update_plan(bundle=fake_app, platform="linux")["mode"] == "manual", "plan: Linux / Docker host never self-replaces")
if os.geteuid() != 0:
    ro = os.path.join(SU, "ro")
    os.makedirs(os.path.join(ro, "Browser2ONVIF.app", "Contents"))
    open(os.path.join(ro, "Browser2ONVIF.app", "Contents", "Info.plist"), "w").write("x")
    os.chmod(ro, 0o500)
    plan = updater.self_update_plan(bundle=os.path.join(ro, "Browser2ONVIF.app"), platform="darwin")
    ok(plan["mode"] == "manual" and "cannot write" in plan["reason"], "plan: read-only /Applications (non-admin) -> manual, DMG fallback")
    os.chmod(ro, 0o700)
ok(updater.self_update_plan(platform="win32")["mode"] == "manual", "plan: Windows dev run (not a frozen exe) -> manual")
setattr(sys, "frozen", True)
ok(updater.self_update_plan(platform="win32")["mode"] == "auto", "plan: installed (frozen) Windows app -> auto")
delattr(sys, "frozen")

section("self-update: staging requires a matching SHA-256")
payload = os.urandom(300000)
psha = hashlib.sha256(payload).hexdigest()
srcf = os.path.join(SU, "src.dmg")
open(srcf, "wb").write(payload)
stage = os.path.join(SU, "stage")
os.makedirs(stage, mode=0o700)
staged_path = updater.stage_verified_file(srcf, psha, stage, "update.dmg")
ok(open(staged_path, "rb").read() == payload and oct(os.stat(staged_path).st_mode & 0o777) == "0o600", "stage: right checksum -> identical private copy")
os.unlink(staged_path)
raises(updater.VerificationError, updater.stage_verified_file, srcf, "0" * 64, stage, "update.dmg")
ok(os.listdir(stage) == [], "stage: wrong checksum -> VerificationError and nothing left behind")
raises(updater.UpdateError, updater.stage_verified_file, srcf, None, stage, "update.dmg")
raises(updater.UpdateError, updater.stage_verified_file, srcf, "", stage, "update.dmg")
raises(updater.UpdateError, updater.stage_verified_file, srcf, psha, stage, "../evil.dmg")
ok(os.listdir(stage) == [], "stage: missing checksum / path traversal name refused (never installs unverified)")

section("self-update: helper script and detached launch")
HS = updater.HELPER_SCRIPT
hs_file = os.path.join(SU, "helper.sh")
open(hs_file, "w").write(HS)
ok(subprocess.run(["/bin/sh", "-n", hs_file]).returncode == 0 and HS.startswith("#!/bin/sh"), "helper: valid POSIX sh syntax")
ok("eval" not in HS and "$(" in HS and not re.search(r"\bsh -c\b", HS), "helper: no eval / sh -c")
ok(all(w in HS for w in ("hdiutil attach", "-readonly", "-nobrowse", "ditto", "com.apple.quarantine", "hdiutil detach", "/usr/bin/open", "Contents/Info.plist")), "helper: mounts read-only, verifies Info.plist, ditto, strips quarantine, detaches, relaunches")
ok(all(f'="$%d"' % n in HS for n in range(1, 7)) and not re.search(r"\$[2-6]", HS.replace('="$', "")), "helper: arguments 2-6 are only read into quoted variables")
calls = []


class FakeProc:
    pid = 4242


def fake_popen(argv, **kw):
    calls.append((argv, kw))
    return FakeProc()


evil = "/tmp/a b;touch HACKED/Browser2ONVIF.app"
wd = tempfile.mkdtemp(prefix="b2o-wd-")
info = updater.launch_self_update("/tmp/x y.dmg", evil, [11, 22], wd, os.path.join(SU, "helper.log"), popen=fake_popen)
argv, kw = calls[0]
ok(isinstance(argv, list) and argv[0] == "/bin/sh" and argv[1] == info["script"] and argv[2:5] == ["/tmp/x y.dmg", evil, os.path.join("/tmp/a b;touch HACKED", ".Browser2ONVIF.app.update-old")]
   and argv[5] == os.path.join(wd, "mnt") and argv[6] == "11 22" and argv[7] == info["status_file"], "launch: every path is one separate argv element (no shell interpolation)")
ok(not kw.get("shell") and kw["start_new_session"] is True and kw["stdin"] == subprocess.DEVNULL and kw["stderr"] == subprocess.STDOUT, "launch: no shell=True, detached session, stdin closed, output to the log")
ok(oct(os.stat(info["script"]).st_mode & 0o777) == "0o700" and info["pid"] == 4242, "launch: helper script is owner-only executable")
ok(not os.path.exists("/tmp/a b;touch HACKED") and not os.path.exists("HACKED"), "launch: nothing was executed from a hostile path")
sf = os.path.join(SU, "st")
ok(updater.read_helper_status(sf, timeout=0.2, poll=0.05).startswith("failed:"), "helper status: timeout -> failed")
open(sf, "w").write("ready\n")
ok(updater.read_helper_status(sf, timeout=1) == "ready", "helper status: ready")

section("self-update: simulated swap, rollback and preflight failure (stubbed hdiutil/ditto/open)")
BIN = os.path.join(SU, "bin")
os.makedirs(BIN)
NEWAPP = os.path.join(SU, "NEWAPP")
os.makedirs(os.path.join(NEWAPP, "Contents"))
open(os.path.join(NEWAPP, "Contents", "Info.plist"), "w").write("new")
open(os.path.join(NEWAPP, "new.txt"), "w").write("new")
OPENLOG = os.path.join(SU, "open.log")


def stub(name, body):
    p = os.path.join(BIN, name)
    open(p, "w").write("#!/bin/sh\n" + body + "\n")
    os.chmod(p, 0o755)
    return p


def build_helper(ditto_ok=True, mount_ok=True):
    stub("hdiutil", 'if [ "$1" = attach ]; then ' + ('mp=""; while [ $# -gt 0 ]; do [ "$1" = -mountpoint ] && mp="$2"; shift; done; cp -R "' + NEWAPP + '" "$mp/Browser2ONVIF.app"; exit 0' if mount_ok else "exit 1") + "; fi; exit 0")
    stub("ditto", 'cp -R "$1" "$2"' if ditto_ok else "exit 1")
    stub("open", 'echo "$@" >> "' + OPENLOG + '"')
    stub("xattr", "exit 0")
    stub("PlistBuddy", "echo com.example.b2o")
    text = HS
    for real, name in (("/usr/bin/hdiutil", "hdiutil"), ("/usr/bin/ditto", "ditto"), ("/usr/bin/open", "open"), ("/usr/bin/xattr", "xattr"), ("/usr/libexec/PlistBuddy", "PlistBuddy")):
        text = text.replace(real, os.path.join(BIN, name))
    p = os.path.join(SU, "helper-sim.sh")
    open(p, "w").write(text)
    return p


def run_helper(**kw):
    script = build_helper(**kw)
    work = tempfile.mkdtemp(prefix="b2o-sim-")
    target = os.path.join(work, "Browser2ONVIF.app")
    os.makedirs(os.path.join(target, "Contents"))
    open(os.path.join(target, "Contents", "Info.plist"), "w").write("old")
    open(os.path.join(target, "old.txt"), "w").write("old")
    backup = os.path.join(work, ".Browser2ONVIF.app.update-old")
    mnt = os.path.join(work, "mnt")
    os.makedirs(mnt)
    dmg = os.path.join(work, "u.dmg")
    open(dmg, "w").write("dmg")
    status = os.path.join(work, "status")
    if os.path.exists(OPENLOG):
        os.unlink(OPENLOG)
    rc = subprocess.run(["/bin/sh", script, dmg, target, backup, mnt, "", status], capture_output=True, text=True, timeout=60).returncode
    st = open(status).read().strip() if os.path.exists(status) else ""
    opened_with = open(OPENLOG).read().strip() if os.path.exists(OPENLOG) else ""
    return dict(rc=rc, target=target, backup=backup, dmg=dmg, status=st, opened=opened_with, mnt=mnt)


r1 = run_helper()
ok(r1["rc"] == 0 and r1["status"] == "ready" and os.path.exists(os.path.join(r1["target"], "new.txt")) and not os.path.exists(os.path.join(r1["target"], "old.txt")), "swap: new app installed")
ok(not os.path.exists(r1["backup"]) and not os.path.exists(r1["dmg"]) and r1["opened"] == r1["target"], "swap: backup and DMG removed, new app launched")
r2 = run_helper(ditto_ok=False)
ok(r2["rc"] != 0 and os.path.exists(os.path.join(r2["target"], "old.txt")) and not os.path.exists(os.path.join(r2["target"], "new.txt")), "rollback: copy failure restores the previous app")
ok(not os.path.exists(r2["backup"]) and r2["opened"] == r2["target"], "rollback: backup consumed and the OLD app relaunched")
r3 = run_helper(mount_ok=False)
ok(r3["rc"] == 1 and r3["status"].startswith("failed") and os.path.exists(os.path.join(r3["target"], "old.txt")) and r3["opened"] == "", "preflight: unmountable DMG -> 'failed', app untouched and left running")

section("self-update: Windows silent Setup and Docker commands")
args = updater.windows_install_args(123, r"C:\Users\Me\App Data\up.log")
ok(all(a in args for a in ("/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/RELAUNCH=1", "/WAITPID=123")) and args[-1].startswith("/LOG="), "windows: silent, no-restart, close-apps, relaunch and wait-for-pid switches")
seen = []
ok(updater.launch_windows_installer(r"C:\t\Setup.exe", 77, "C:\\l.log", shell_execute=lambda *a: seen.append(a) or 33) is True and seen[0][1] == "runas" and seen[0][2] == r"C:\t\Setup.exe" and "/WAITPID=77" in seen[0][3], "windows: ShellExecute 'runas' with the verified Setup path")
raises(updater.UpdateError, updater.launch_windows_installer, "C:\\Setup.exe", 1, "l", shell_execute=lambda *a: 5)
iss = open(os.path.join(ROOT, "windows", "installer.iss"), encoding="utf-8").read()
ok("CloseApplications=yes" in iss and "{param:WAITPID|0}" in iss and "{param:RELAUNCH|0}" in iss and "Check: ShouldRelaunch" in iss and "runasoriginaluser" in iss and "skipifsilent" in iss and "[Code]" in iss, "installer.iss: waits for the app, relaunches after a silent update, interactive Launch checkbox intact")
d = updater.docker_update_info("v2.0.0-alpha.6")
cmds = [c["command"] for c in d["commands"]]
ok(d["image"] == updater.DOCKER_IMAGE + ":2.0.0-alpha.6" and "docker compose pull && docker compose up -d" in cmds and ("docker pull " + d["image"]) in cmds and any("Apply Update" in c for c in cmds), "docker: copyable compose / pull / Unraid commands for the new tag")
ok(re.fullmatch(r"[A-Za-z0-9._:/-]+", updater.docker_update_info("x; rm -rf /")["image"]), "docker: hostile version text is sanitised in the pull command")

section("self-update: Controller install flow (macOS helper, Windows Setup, Docker, safety)")
tmpdl = os.path.join(SU, "dl")
os.makedirs(tmpdl)
dl_file = os.path.join(tmpdl, "Browser2ONVIF-9.9.9-macOS.dmg")
open(dl_file, "wb").write(payload)
RESULT = {"status": "update_available", "latest_version": "9.9.9", "download_url": "https://x.example/a.dmg", "sha256": psha,
          "feed_url": "https://api.github.com/x", "macos_compatible": True, "eligible": True}
orig = {k: getattr(updater, k) for k in ("download_and_verify_update", "self_update_plan", "launch_self_update", "read_helper_status", "launch_windows_installer")}
orig_win, orig_linux = ui_server.platform_compat.is_windows, ui_server.platform_compat.linux_runtime
quits, launches = [], []
ctl._request_app_quit = lambda: quits.append(1)


def info_for(verified=True):
    return lambda *a, **k: {"path": dl_file, "sha256": psha, "verified": verified, "size": len(payload)}


def run_worker(plan, verified=True, helper_status="ready", windows=False, decline=False):
    quits.clear(); launches.clear(); opened.clear()
    updater.download_and_verify_update = info_for(verified)
    updater.self_update_plan = lambda *a, **k: plan
    updater.read_helper_status = lambda *a, **k: helper_status
    def fake_helper(dmg, target, pids, work, log):
        launches.append(("mac", dmg, target, pids))
        ok(updater.hashlib.sha256(open(dmg, "rb").read()).hexdigest() == psha and os.path.dirname(dmg) == work, "worker: helper is given the re-verified private staged copy")
        return {"status_file": os.path.join(work, "status"), "pid": 1}
    updater.launch_self_update = fake_helper
    def fake_win(setup, pid, log):
        launches.append(("win", setup, pid))
        if decline:
            raise updater.UpdateError("Windows did not start the installer. The administrator prompt may have been declined, so nothing was changed.")
        return True
    updater.launch_windows_installer = fake_win
    ui_server.platform_compat.is_windows = lambda: windows
    ctl.update_download = {"state": "downloading"}
    ctl._install_update_worker(dict(RESULT))
    return dict(ctl.update_download)


try:
    st = run_worker({"mode": "auto", "target": real_app, "reason": ""})
    ok(st["state"] == "restarting" and st["install"] if "install" in st else st["state"] == "restarting", "worker (macOS): verified -> helper launched -> 'restarting'")
    ok(launches and launches[0][0] == "mac" and launches[0][2] == real_app and os.getpid() in launches[0][3] and quits == [1], "worker (macOS): helper targets the installed .app and the app quits itself")
    st = run_worker({"mode": "auto", "target": real_app, "reason": ""}, helper_status="failed: could not mount the update disk image")
    ok(st["state"] == "error" and "could not mount" in st["message"] and quits == [] and "Nothing was changed" in st["message"], "worker (macOS): preflight failure -> error, app keeps running")
    st = run_worker({"mode": "auto", "target": real_app, "reason": ""}, verified=False)
    ok(st["state"] == "done" and launches == [] and quits == [] and opened and "not installed automatically" in st["message"], "worker: no published SHA-256 -> never auto-installed, installer opened instead")
    st = run_worker({"mode": "manual", "target": None, "reason": "This account cannot write to /Applications, so the app cannot replace itself."})
    ok(st["state"] == "done" and launches == [] and quits == [] and opened == [dl_file] and "cannot write" in st["message"], "worker: /Applications not writable / dev checkout -> verified DMG opened with a clear message")
    st = run_worker({"mode": "auto", "target": None, "reason": ""}, windows=True)
    ok(st["state"] == "restarting" and launches and launches[0][0] == "win" and os.path.dirname(launches[0][1]) != tmpdl and quits == [1], "worker (Windows): verified Setup.exe launched silently from a private copy, app quits")
    st = run_worker({"mode": "auto", "target": None, "reason": ""}, windows=True, decline=True)
    ok(st["state"] == "error" and "administrator prompt" in st["message"] and quits == [], "worker (Windows): UAC declined -> error, app keeps running")
    updater.download_and_verify_update = orig["download_and_verify_update"]

    def boom(*a, **k):
        raise updater.VerificationError("does not match its published SHA-256 checksum")
    updater.download_and_verify_update = boom
    quits.clear(); launches.clear()
    ctl.update_download = {"state": "downloading"}
    ctl._install_update_worker(dict(RESULT))
    ok(ctl.update_download["state"] == "error" and ctl.update_download.get("verification_failed") and quits == [] and launches == [], "worker: checksum mismatch -> error, nothing installed")
finally:
    for k, v in orig.items():
        setattr(updater, k, v)
    ui_server.platform_compat.is_windows = orig_win
    ui_server.platform_compat.linux_runtime = orig_linux
stat = ctl.update_status()
ok(stat["self_update"] is False and "self_update_reason" in stat and stat["docker_update"] is None, "status: self_update false for a dev checkout, no docker block")
ui_server.platform_compat.linux_runtime = lambda: True
ctl.update_result = dict(RESULT)
stat = ctl.update_status()
ok(stat["self_update"] is False and stat["docker_update"]["image"].endswith(":9.9.9"), "status (Docker): copyable update commands returned for the latest version")
raises(RuntimeError, ctl.start_update_install)
ui_server.platform_compat.linux_runtime = orig_linux
ctl.update_result = None
ctl.update_download = {"state": "idle"}
raises(RuntimeError, ctl.start_update_install)
ctl.update_download = {"state": "installing"}
ok(ctl.start_update_install()["state"] == "installing", "install: a second click while installing is a no-op")
ctl.update_download = {"state": "idle"}
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)   # the earlier server was shut down by the auto-check tests
httpd.daemon_threads = True
ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{httpd.server_address[1]}"
ok(api("POST", "/api/updates/install", {}, auth=False)[0] == 401, "POST /api/updates/install needs the token")
ok(api("POST", "/api/updates/install", {}, headers={"Origin": "http://evil.example"})[0] == 403, "POST /api/updates/install refuses a foreign Origin")
ok(api("POST", "/api/updates/install", {})[0] == 409, "POST /api/updates/install before a check -> 409")

section("self-update: UI / native shell / build wiring")
mm2 = open(os.path.join(ROOT, "macos_shell", "main.m"), encoding="utf-8").read()
ok('@"B2O_QUIT_FOR_UPDATE"' in mm2 and "[NSApp terminate:nil]" in mm2, "main.m: engine's quit line terminates the app gracefully")
ok('B2O_QUIT_FOR_UPDATE' in open(os.path.join(ROOT, "ui_server.py"), encoding="utf-8").read(), "ui_server.py prints the quit line the shell listens for")
html2 = open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8").read()
js2 = open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()
ok(all(f'id="{i}"' in html2 for i in ("updateInstall", "updateInstallNote", "updateDocker")) and "Update Now" in html2, "index.html: Update Now button, status note, docker panel")
ok("/api/updates/install" in js2 and "startReconnectPoll" in js2 and "location.reload()" in js2 and "navigator.clipboard" in js2 and "'restarting'" in js2 and "self_update" in js2 and "docker_update" in js2, "app.js: install call, restart reconnect poll, docker copy buttons")
ok(not re.search(r"innerHTML|insertAdjacentHTML", js2.split("function copyText")[1].split("function renderUpdateModal")[0]), "docker panel is built with textContent / createElement only")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
