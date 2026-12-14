#!/usr/bin/env python3
"""Diagnostics & Support tests: the privacy scrubber, the scrubbed .zip, /api/diagnostics and /api/diagnostics/export.

Runs anywhere (no Mac, no Docker, no cameras needed):

    python3 tests/test_diagnostics.py        # or: python3 -m unittest -v tests/test_diagnostics.py
"""
import unittest.mock
import http.client, io, json, os, re, subprocess, sys, tempfile, threading, unittest, zipfile
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-diag-")
os.environ["HOME"] = TMP
for _name in [k for k in os.environ if k.startswith("B2O_")]:
    del os.environ[_name]
sys.path.insert(0, ROOT)

import app_core, camera, diagnostics, platform_compat, ui_server  # noqa: E402
from diagnostics import scrub_text  # noqa: E402

SECRETS = ["hunter2", "supersecret", "abc123", "xyz", "asmith", "jdoe", "user@example.com", "AA:BB:CC:DD:EE:FF",
           "10.12.34.56", "192.168.1.50", "10.12.34.78", "172.20.5.9", "8.8.8.8", "203.0.113.77"]


class Runtime:
    def __init__(self, state="running", encoder="h264_videotoolbox"):
        self.state, self.encoder, self.frames = state, encoder, 1234
        self.detail = "Streaming Front Porch Cam at rtsp://admin:hunter2@10.12.34.78:8600/live"
        self.advertised_ip, self.rtsp_url, self.device_xaddr = "10.12.34.56", "rtsp://10.12.34.56:8600/live", "http://10.12.34.56:8100/x"


class FakeController:
    closed = False

    def __init__(self):
        self.config = {
            "cameras": [
                {"id": "11111111-aaaa", "name": "Front Porch Cam", "url": "https://admin:hunter2@cams.example.org/live?token=abc123",
                 "headless": True},
                {"id": "22222222-bbbb", "name": "Garage Window", "source_type": "window", "window_id": 7,
                 "app_name": "SecretApp", "window_title": "Quarterly Budget - asmith", "bundle_id": "com.secret.app"},
            ],
            "start_on_open": True, "open_at_login": False,
            "unifi_host": "10.12.34.1", "unifi_username": "protect-admin", "unifi_password_saved": True,
        }
        self.runtimes = {"11111111-aaaa": Runtime(), "22222222-bbbb": Runtime("stopped", "")}
        self.logs = []

    def cameras(self):
        return list(self.config["cameras"])

    def build_expiry(self):
        return {"channel": "alpha"}

    def state(self, include_logs=False):
        return {"cameras": []}


def write_log(lines):
    with open(app_core.log_path(), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


class ScrubTextTests(unittest.TestCase):
    def gone(self, text, *secrets):
        out = scrub_text(text)
        for secret in secrets:
            self.assertNotIn(secret, out, f"{secret!r} leaked in {out!r}")
        return out

    def test_ipv4_private_and_public(self):
        out = self.gone("a 10.12.34.56 b 192.168.1.50, c 172.20.5.9. d 8.8.8.8 e 203.0.113.77;", "10.12.34.56", "192.168.1.50",
                        "172.20.5.9", "8.8.8.8", "203.0.113.77")
        self.assertEqual(out.count("[REDACTED_IP]"), 5)

    def test_loopback_and_unspecified_kept(self):
        self.assertEqual(scrub_text("bind 127.0.0.1 and 0.0.0.0 ok"), "bind 127.0.0.1 and 0.0.0.0 ok")

    def test_not_an_ip(self):
        self.assertEqual(scrub_text("ffmpeg 6.1.1 build 1.2.3.4.5 at 12:34:56"), "ffmpeg 6.1.1 build 1.2.3.4.5 at 12:34:56")

    def test_ipv6(self):
        self.gone("link fe80::1ab:2cd and 2001:db8:85a3::8a2e:370:7334", "fe80::1ab", "2001:db8")
        self.assertIn("::1", scrub_text("loopback ::1"))

    def test_rtsp_credentials(self):
        out = self.gone("opened rtsp://admin:hunter2@10.12.34.78:8600/live ok", "hunter2", "admin:", "10.12.34.78")
        self.assertIn("[REDACTED_URL]", out)

    def test_https_credentials_even_on_allowed_hosts(self):
        out = self.gone("clone https://bob:ghp_secretpw@github.com/funnelcloudservices/browser2onvif.git", "ghp_secretpw", "bob:")
        self.assertIn("[REDACTED", out)

    def test_bearer_and_token_headers(self):
        self.gone("Authorization: Bearer supersecret", "supersecret")
        self.gone("authorization: Basic YWRtaW46aHVudGVyMg==", "YWRtaW46")
        self.gone("X-B2O-Token: tok-1234567890abcdef", "tok-1234567890abcdef")
        self.gone("X-Auth-Token: tok-1234567890abcdef", "tok-1234567890abcdef")
        self.gone("Cookie: sid=abc123; theme=dark", "abc123")

    def test_query_params(self):
        out = self.gone("GET /x?token=abc123&password=xyz&api_key=k1&apikey=k2&key=k3&passwd=p4&secret=s5&auth=a6&session=s7&cookie=c8&ok=1",
                        "abc123", "xyz", "k1", "k2", "k3", "p4", "s5", "a6", "s7", "c8")
        self.assertIn("ok=1", out)
        self.assertIn("token=[REDACTED]", out)

    def test_json_style_secrets(self):
        self.gone('{"password": "hunter2", "api_key": "k-77"}', "hunter2", "k-77")

    def test_camera_urls_redacted_but_project_links_kept(self):
        out = self.gone("loading https://cams.example.org/live?x=1 and http://192.168.1.50/stream", "cams.example.org", "192.168.1.50")
        self.assertEqual(out.count("[REDACTED_URL]"), 2)
        for keep in ("https://github.com/funnelcloudservices/browser2onvif/issues/new", "https://browser2onvif.com/",
                     "https://www.browser2onvif.com/docs", "http://localhost:8090/", "http://127.0.0.1:8090/x"):
            self.assertEqual(scrub_text("see " + keep), "see " + keep)
        self.assertIn("[REDACTED_URL]", scrub_text("https://github.com.evil.example/funnelcloudservices/browser2onvif"))
        self.assertIn("[REDACTED_URL]", scrub_text("https://github.com/someoneelse/repo"))

    def test_trailing_punctuation_after_url(self):
        self.assertEqual(scrub_text("fetch http://cam.example.org/a."), "fetch [REDACTED_URL].")

    def test_home_directories(self):
        out = self.gone("/Users/asmith/Documents/x.json", "asmith")
        self.assertIn("/Users/[REDACTED]/Documents", out)
        out = self.gone(r"C:\Users\jdoe\AppData\Local\b2o", "jdoe")
        self.assertIn("AppData", out)
        self.assertIn(r"C:\Users\[REDACTED]\AppData", out)
        self.gone("cwd /home/jdoe/.config", "jdoe")
        self.gone("C:/Users/jdoe/x", "jdoe")
        self.assertEqual(scrub_text("/Users/[REDACTED]/x"), "/Users/[REDACTED]/x")   # idempotent

    def test_email_and_mac(self):
        out = self.gone("contact user@example.com mac AA:BB:CC:DD:EE:FF and aa-bb-cc-dd-ee-0f", "user@example.com", "AA:BB:CC", "aa-bb-cc")
        self.assertIn("[REDACTED_EMAIL]", out)
        self.assertEqual(out.count("[REDACTED_MAC]"), 2)

    def test_terms_replace_camera_names(self):
        out = scrub_text("Front Porch Cam: encoding with libx264.", {"Front Porch Cam": "cam_1"})
        self.assertEqual(out, "cam_1: encoding with libx264.")

    def test_everything_at_once_and_idempotent(self):
        blob = ("rtsp://admin:hunter2@10.12.34.78:8600/live Authorization: Bearer supersecret ?token=abc123&password=xyz "
                "/Users/asmith/Documents/x C:\\Users\\jdoe\\AppData\\y user@example.com AA:BB:CC:DD:EE:FF 192.168.1.50 8.8.8.8")
        out = self.gone(blob, *SECRETS[:11])
        self.assertEqual(scrub_text(out), out)


class DiagnosticsDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = FakeController()
        write_log([f"line {i}" for i in range(400)] + ["Front Porch Cam: encoding with h264_videotoolbox.", "Garage Window: capturing 'Quarterly Budget - asmith'",
                   "rtsp://admin:hunter2@10.12.34.78:8600/live", "Authorization: Bearer supersecret",
                   "GET /x?token=abc123&password=xyz from 192.168.1.50", "/Users/asmith/Documents/x user@example.com AA:BB:CC:DD:EE:FF",
                   r"C:\Users\jdoe\AppData\Local\x 8.8.8.8 10.12.34.56 hostname-check"])

    def test_summary_fields(self):
        info = diagnostics.summary(self.ctl)
        for key in ("app_version", "os", "os_release", "arch", "python_version", "docker_mode", "ffmpeg_version", "encoders",
                    "camera_count", "running_cameras", "source_types", "uptime_seconds", "github_issue_url"):
            self.assertIn(key, info)
        self.assertEqual(info["camera_count"], 2)
        self.assertEqual(info["running_cameras"], 1)
        self.assertEqual(info["source_types"], {"webpage": 1, "window": 1})
        self.assertIsInstance(info["uptime_seconds"], int)
        self.assertIsInstance(info["docker_mode"], bool)
        self.assertEqual(info["encoders_in_use"], ["h264_videotoolbox"])

    def test_issue_url_well_formed_and_clean(self):
        url = diagnostics.summary(self.ctl)["github_issue_url"]
        parsed = urlparse(url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ("https", "github.com", "/funnelcloudservices/browser2onvif/issues/new"))
        query = parse_qs(parsed.query)
        self.assertEqual(set(query), {"title", "body"})
        body = query["body"][0]
        for needle in ("Steps to reproduce", "Expected", "Actual", "attach your scrubbed diagnostics .zip", "Browser2ONVIF:", "OS:",
                       "Mode:", "Encoder:", "Cameras: 2 (1 running)"):
            self.assertIn(needle, body)
        self.assertLess(len(url), 6000)
        for secret in SECRETS + ["Front Porch", "Garage Window", "SecretApp", "cams.example.org", "protect-admin"]:
            self.assertNotIn(secret, url + body)

    def test_zip_contents_and_no_leaks(self):
        data, filename = diagnostics.build_diagnostics_zip(self.ctl)
        self.assertRegex(filename, r"^browser2onvif-diagnostics-\d{8}-\d{6}\.zip$")
        archive = zipfile.ZipFile(io.BytesIO(data))
        self.assertIsNone(archive.testzip())
        self.assertEqual(sorted(archive.namelist()), ["README.txt", "config.json", "logs.txt", "system.json"])
        texts = {name: archive.read(name).decode("utf-8") for name in archive.namelist() if name != "config.json"}
        report = json.loads(texts["system.json"])
        self.assertEqual(sorted(report["cameras"]), ["cam_1", "cam_2"])
        self.assertEqual(report["cameras"]["cam_1"]["source_type"], "webpage")
        self.assertEqual(report["cameras"]["cam_1"]["resolution"], f"{camera.WIDTH}x{camera.HEIGHT}")
        self.assertEqual(report["cameras"]["cam_1"]["encoder"], "h264_videotoolbox")
        self.assertEqual(report["cameras"]["cam_1"]["state"], "running")
        self.assertEqual(report["cameras"]["cam_2"]["source_type"], "window")
        self.assertEqual(report["camera_count"], 2)
        self.assertNotIn("github_issue_url", report)
        self.assertIn("never sent", texts["README.txt"].lower().replace("not sent anywhere", "never sent"))
        everything = "\n".join(texts.values())
        leaks = SECRETS + ["Front Porch", "Garage Window", "SecretApp", "Quarterly Budget", "com.secret.app", "cams.example.org",
                           "protect-admin", "rtsp://", "Bearer"]
        for secret in leaks:
            self.assertNotIn(secret, everything, f"{secret!r} leaked into the diagnostics zip")
        self.assertIsNone(re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", everything.replace("127.0.0.1", "").replace("0.0.0.0", "")
                                    .replace(report["python_version"], "").replace(report["app_version"], "").replace(report["os_release"], "")
                                    .replace(report["ffmpeg_version"] or "-", "")))
        self.assertIn("cam_1: encoding with h264_videotoolbox.", texts["logs.txt"])
        self.assertIn("hostname-check", texts["logs.txt"])
        self.assertIn("line 0\n", texts["logs.txt"])   # far below the ~5 MB cap: the whole log is included

    def test_cameras_json_untouched(self):
        before = os.path.exists(app_core.config_path())
        diagnostics.build_diagnostics_zip(self.ctl)
        self.assertEqual(os.path.exists(app_core.config_path()), before)

    def test_save_diagnostics_zip(self):
        folder = tempfile.mkdtemp(prefix="b2o-dl-")
        path = diagnostics.save_diagnostics_zip(self.ctl, folder)
        self.assertTrue(path.startswith(folder) and path.endswith(".zip"))
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        self.assertIn("system.json", zipfile.ZipFile(path).namelist())


class DiagnosticsHttpTests(unittest.TestCase):
    TOKEN = "tok-" + "x" * 28

    def serve(self, remote=False):
        class H(ui_server.Handler):
            pass
        H.controller, H.token, H.remote, H.password, H.username = DiagnosticsDataTests.ctl, self.TOKEN, remote, "", "admin"
        H.allowed_hosts, H._failures = (), {}
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        server.daemon_threads = True
        H.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return H.port

    def get(self, port, path, token=True, method="GET", extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Host": f"127.0.0.1:{port}"}
        if token:
            headers["X-Auth-Token"] = self.TOKEN
        headers.update(extra or {})
        conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body, response

    def test_endpoints_need_the_token(self):
        for remote in (False, True):   # desktop (loopback) and Docker (LAN token) auth
            port = self.serve(remote=remote)
            for path in ("/api/diagnostics", "/api/diagnostics/export"):
                self.assertEqual(self.get(port, path, token=False)[0], 401, f"{path} remote={remote}")
                self.assertEqual(self.get(port, path, extra={"X-Auth-Token": "wrong-token-wrong-token"})[0], 401)
            self.assertEqual(self.get(port, "/api/diagnostics/save", token=False, method="POST")[0], 401)

    def test_bad_host_and_cross_origin_blocked(self):
        port = self.serve()
        self.assertEqual(self.get(port, "/api/diagnostics", extra={"Host": "evil.example.com"})[0], 403)
        self.assertEqual(self.get(port, "/api/diagnostics/export", extra={"Origin": "http://evil.example.com"})[0], 403)

    def test_api_diagnostics(self):
        port = self.serve()
        status, body, response = self.get(port, "/api/diagnostics")
        self.assertEqual(status, 200)
        self.assertIn("application/json", response.getheader("Content-Type"))
        info = json.loads(body)
        self.assertEqual(info["camera_count"], 2)
        parsed = urlparse(info["github_issue_url"])
        self.assertEqual((parsed.netloc, parsed.path), ("github.com", "/funnelcloudservices/browser2onvif/issues/new"))
        for secret in SECRETS + ["Front Porch", "cams.example.org"]:
            self.assertNotIn(secret, body.decode() + info["github_issue_url"])

    def test_api_diagnostics_export(self):
        port = self.serve()
        status, body, response = self.get(port, "/api/diagnostics/export")
        self.assertEqual(status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/zip")
        self.assertRegex(response.getheader("Content-Disposition"),
                         r'^attachment; filename="browser2onvif-diagnostics-\d{8}-\d{6}\.zip"$')
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        archive = zipfile.ZipFile(io.BytesIO(body))
        self.assertEqual(sorted(archive.namelist()), ["README.txt", "config.json", "logs.txt", "system.json"])
        joined = "".join(archive.read(n).decode() for n in archive.namelist() if n != "config.json")
        config = json.loads(archive.read("config.json"))
        self.assertEqual(config["cameras"][0]["name"], "cam_1")
        self.assertNotIn("hunter2", json.dumps(config))
        for secret in SECRETS + ["Front Porch", "cams.example.org"]:
            self.assertNotIn(secret, joined)

    def test_save_is_refused_on_headless_linux(self):
        port = self.serve(remote=True)
        old = platform_compat.DOCKER_OVERRIDE, platform_compat.OVERRIDE
        platform_compat.DOCKER_OVERRIDE, platform_compat.OVERRIDE = True, "linux"
        try:
            self.assertEqual(self.get(port, "/api/diagnostics/save", method="POST")[0], 400)
        finally:
            platform_compat.DOCKER_OVERRIDE, platform_compat.OVERRIDE = old


class FullVersionTests(unittest.TestCase):
    """A macOS build whose Info.plist has CFBundleShortVersionString 2.0.0 and B2OVersion 2.0.0-alpha.4."""

    def setUp(self):
        import plistlib, updater
        self.updater = updater
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plist = os.path.join(tmp.name, "Info.plist")
        with open(self.plist, "wb") as handle:
            plistlib.dump({"CFBundleShortVersionString": "2.0.0", "CFBundleVersion": "2.0.0", "B2OVersion": "2.0.0-alpha.4"}, handle)
        real = updater.get_current_version
        updater.get_current_version = lambda info_plist=None, build_info_json=None: real(info_plist or self.plist, build_info_json)
        self.addCleanup(setattr, updater, "get_current_version", real)

    def test_summary_report_and_issue_use_full_version(self):
        ctl = DiagnosticsDataTests.ctl
        self.assertEqual(diagnostics.summary(ctl)["app_version"], "2.0.0-alpha.4")
        self.assertEqual(diagnostics.system_report(ctl)["app_version"], "2.0.0-alpha.4")
        body = parse_qs(urlparse(diagnostics.summary(ctl)["github_issue_url"]).query)["body"][0]
        self.assertIn("2.0.0-alpha.4", body)
        data, _ = diagnostics.build_diagnostics_zip(ctl)
        report = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("system.json"))
        self.assertEqual(report["app_version"], "2.0.0-alpha.4")

    def test_api_diagnostics_and_update_status_show_full_version(self):
        http = DiagnosticsHttpTests("test_api_diagnostics")
        port = http.serve()
        try:
            status, body, _ = http.get(port, "/api/diagnostics")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["app_version"], "2.0.0-alpha.4")
        finally:
            http.doCleanups()
        # Settings -> Software Updates reads Controller.update_status()["current_version"]
        import types
        stand_in = types.SimpleNamespace(update_state_lock=threading.Lock(), update_result=None, update_download={}, config={},
                                         _update_view=lambda result: result)
        self.assertEqual(ui_server.Controller.update_status(stand_in)["current_version"], "2.0.0-alpha.4")


class UiAndPackagingTests(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
            return handle.read()

    def test_ui_wiring(self):
        html, js, css = self.read("ui", "index.html"), self.read("ui", "app.js"), self.read("ui", "styles.css")
        for needle in ("Diagnostics &amp; Support", 'id="diagDownload"', 'id="diagReport"', "Download Diagnostics Bundle (.zip)",
                       "Report Issue on GitHub", "nothing is ever sent automatically", "safe to attach to a GitHub issue, but please review it first"):
            self.assertIn(needle, html)
        for needle in ("/api/diagnostics/export", "/api/diagnostics'", "X-Auth-Token", "noopener noreferrer", "wireDiagnostics()"):
            self.assertIn(needle, js)
        self.assertIn(".diagnostics-panel", css)

    def test_shipped_in_every_build(self):
        self.assertRegex(self.read("build_app.sh"), r"(?m)^PY_FILES=\(.*\bdiagnostics\.py\b")
        self.assertIn('"diagnostics"', self.read("windows", "build_win.ps1"))
        self.assertIn("tests/test_diagnostics.py", self.read(".github", "workflows", "build-release.yml"))

    def test_no_network_imports(self):
        source = self.read("diagnostics.py")
        for banned in ("import requests", "urllib.request", "http.client", "import socket\nimport socketserver", "urlopen", ".connect("):
            self.assertNotIn(banned, source, "diagnostics.py must never talk to the network")

    @unittest.skipUnless(subprocess.run(["which", "node"], capture_output=True).returncode == 0, "node not installed")
    def test_app_js_syntax(self):
        self.assertEqual(subprocess.run(["node", "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True).returncode, 0)


class RedactConfigTests(unittest.TestCase):
    """config.json in the bundle: scrubbed like logs.txt (names -> cam_N, IPs / URLs / hosts masked), ports and switches kept."""

    CONFIG = {
        "cameras": [
            {"id": "11111111-aaaa", "name": "Front Porch Cam", "dedicated_ip": True, "assigned_ip": "10.0.0.200",
             "url": "https://admin:hunter2@cams.example.org:8443/live/view?token=abc123&x=1#frag", "headless": True,
             "fps": 15, "width": 1920, "audio": True, "audio_gain_db": -3.5, "onvif_port": 8100,
             "auto_refresh": {"crash": True, "frozen_minutes": 10},
             "overlays": [{"type": "text", "text": "Neelee's office"}]},
            {"id": "22222222-bbbb", "name": "Garage Window", "source_type": "window", "window_title": "Quarterly Budget - asmith",
             "app_name": "Numbers", "notes": "mail me at user@example.com from /Users/asmith/x via 8.8.8.8 or 10.0.0.67; Garage Window is dark"},
        ],
        "unifi_host": "10.0.0.205", "unifi_username": "protect-admin", "unifi_password": "supersecret",
        "unifi_api_key": "k-123456", "unifi_api_key_saved": True, "unifi_password_saved": True,
        "blueiris_host": "nvr.example.org:81", "blueiris_user": "bi-user", "onvif_username": "camadmin",
        "onvif_require_auth": False, "onvif_password_saved": False, "update_feed_url": "https://u:p@feeds.example.org/u.json?sig=zzz",
        "open_at_login": True, "start_on_open": True, "ui_token": "tok-999",
        "alerts": {"enabled": True, "webhook_url": "http://10.0.0.12:8123/api/webhook/abc-secret-id", "storm_count": 3},
        "nested": {"deeper": [{"Authorization": "Bearer xyz"}, {"session_cookie": "c=1"}, {"private_key": "-----BEGIN"}],
                   "key": "raw-key", "client_secret": "s3", "PassWord": "upper", "ssh_pass": "p4ss"},
        "public_host": "203.0.113.77", "mac": "AA:BB:CC:DD:EE:FF", "extra": {"username": ""},
    }

    def setUp(self):
        self.original = json.loads(json.dumps(self.CONFIG))
        self.out = diagnostics.redact_config(self.CONFIG)
        self.text = json.dumps(self.out)

    def test_secrets_removed_at_any_depth(self):
        for secret in ("hunter2", "abc123", "supersecret", "k-123456", "tok-999", "Bearer xyz", "c=1", "BEGIN", "raw-key",
                       "s3\"", "upper", "zzz", "u:p@", "p4ss", "abc-secret-id"):
            self.assertNotIn(secret, self.text, secret)
        self.assertEqual(self.out["unifi_password"], "[REDACTED]")
        self.assertEqual(self.out["nested"]["deeper"][0]["Authorization"], "[REDACTED]")
        self.assertEqual(self.out["nested"]["PassWord"], "[REDACTED]")
        self.assertEqual(self.out["alerts"]["webhook_url"], "[REDACTED]")
        self.assertIs(self.out["alerts"]["enabled"], True)
        self.assertEqual(self.out["alerts"]["storm_count"], 3)

    def test_camera_names_become_cam_labels_everywhere(self):
        self.assertEqual([c["name"] for c in self.out["cameras"]], ["cam_1", "cam_2"])
        for name in ("Front Porch", "Garage Window"):
            self.assertNotIn(name, self.text)
        self.assertIn("cam_2 is dark", self.out["cameras"][1]["notes"])   # the same label the logs use

    def test_no_ip_address_survives_not_even_lan_ones(self):
        self.assertEqual(self.out["cameras"][0]["assigned_ip"], "[REDACTED_IP]")
        self.assertEqual(self.out["unifi_host"], "[REDACTED_HOST]")
        self.assertEqual(self.out["public_host"], "[REDACTED_HOST]")
        self.assertEqual(self.out["blueiris_host"], "[REDACTED_HOST]")
        self.assertIsNone(re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", self.text))
        notes = self.out["cameras"][1]["notes"]
        self.assertEqual(notes.count("[REDACTED_IP]"), 2)
        self.assertEqual(self.out["mac"], "[REDACTED_MAC]")

    def test_page_hosts_and_paths_match_the_log_scrubber(self):
        self.assertEqual(self.out["cameras"][0]["url"], "[REDACTED_URL]")
        self.assertEqual(self.out["update_feed_url"], "[REDACTED_URL]")
        for leak in ("cams.example.org", "live/view", "8443", "feeds.example.org", "u.json"):
            self.assertNotIn(leak, self.text)
        free = diagnostics.redact_config({"note": "see https://x.org/a?b=c now"})["note"]
        self.assertEqual(free, diagnostics.scrub_text("see https://x.org/a?b=c now"))
        project = "https://github.com/funnelcloudservices/browser2onvif/releases"
        self.assertEqual(diagnostics.redact_config({"feed": project})["feed"], project)   # project links stay, as in the logs

    def test_user_names_emails_titles_and_home_dirs_masked(self):
        for secret in ("protect-admin", "bi-user", "camadmin", "user@example.com", "asmith", "Quarterly Budget", "Neelee"):
            self.assertNotIn(secret, self.text, secret)
        self.assertEqual(self.out["cameras"][1]["window_title"], "[REDACTED_WINDOW_TITLE]")
        self.assertIn("/Users/[REDACTED]/x", self.out["cameras"][1]["notes"])
        self.assertEqual(self.out["extra"]["username"], "")

    def test_ids_ports_numbers_and_switches_kept(self):
        cam = self.out["cameras"][0]
        self.assertEqual((cam["id"], cam["fps"], cam["width"], cam["onvif_port"], cam["audio_gain_db"]),
                         ("11111111-aaaa", 15, 1920, 8100, -3.5))
        self.assertEqual(cam["auto_refresh"], {"crash": True, "frozen_minutes": 10})
        self.assertIs(cam["dedicated_ip"], True)
        self.assertEqual(self.out["cameras"][1]["app_name"], "[REDACTED_APP_NAME]")   # same as the logs
        for flag in ("unifi_api_key_saved", "unifi_password_saved", "open_at_login", "start_on_open"):
            self.assertIs(self.out[flag], True, flag)
        self.assertIs(self.out["onvif_require_auth"], False)

    def test_overlays_reduced_to_summary(self):
        self.assertNotIn("Neelee", self.text)
        self.assertEqual(self.out["cameras"][0]["overlays"], diagnostics.overlays.summary(self.CONFIG["cameras"][0]["overlays"]))

    def test_input_untouched_idempotent_and_json(self):
        self.assertEqual(self.CONFIG, self.original)
        self.assertEqual(diagnostics.redact_config(self.out), self.out)
        json.loads(self.text)
        self.assertEqual(diagnostics.redact_config(None), {})
        self.assertEqual(diagnostics.redact_config({"blob": b"raw"})["blob"], "[REDACTED]")

    def test_short_camera_names_do_not_mangle_other_values(self):
        out = diagnostics.redact_config({"cameras": [{"id": "x", "name": "A", "fps": 15, "title": "Alpha"}]})
        self.assertEqual((out["cameras"][0]["name"], out["cameras"][0]["title"]), ("cam_1", "Alpha"))


class BundleContentTests(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        lost = self.ctl.runtimes["11111111-aaaa"]
        lost.address_lost, lost.state, lost.audio_state = True, "error", "running"
        lost.auto_refresh_info = lambda: {"count": 3, "last_reason": "crash", "last_at": 1.0}
        self.ctl._adoption_cache = (("k",), 0.0, {"ok": True, "reason": "", "adopted": 1, "total": 1, "configured": True,
                                                  "cameras": {"11111111-aaaa": {"state": "adopted_offline"}}})
        write_log(["fresh line", "Front Porch Cam: address lost from 10.12.34.56"])

    def bundle(self):
        data, _name = diagnostics.build_diagnostics_zip(self.ctl)
        archive = zipfile.ZipFile(io.BytesIO(data))
        return {n: archive.read(n).decode("utf-8") for n in archive.namelist()}

    def test_only_the_four_known_files(self):
        self.assertEqual(sorted(self.bundle()), ["README.txt", "config.json", "logs.txt", "system.json"])

    def test_system_json_runtime_build_and_protect(self):
        report = json.loads(self.bundle()["system.json"])
        cam = report["cameras"]["cam_1"]
        self.assertEqual((cam["address_lost"], cam["offline"], cam["state"]), (True, True, "error"))
        self.assertEqual(cam["auto_refresh"], {"count": 3, "last_reason": "crash"})
        self.assertEqual((cam["audio_state"], cam["protect"]), ("running", "adopted_offline"))
        self.assertEqual(report["cameras"]["cam_2"]["protect"], "not checked")
        self.assertEqual(report["protect"]["adopted"], 1)
        self.assertTrue(report["protect"]["checked"])
        self.assertEqual(report["build"]["channel"], "alpha")
        for key in ("app_version", "os", "os_release", "arch", "ffmpeg_version"):
            self.assertIn(key, report)

    def test_protect_not_checked_without_cache_and_never_fetches(self):
        self.ctl._adoption_cache = None
        self.ctl.adoption_status = mock_fail = unittest.mock.Mock(side_effect=AssertionError("must not call Protect"))
        report = json.loads(self.bundle()["system.json"])
        self.assertEqual(report["protect"], {"checked": False})
        mock_fail.assert_not_called()

    def test_config_json_redacted_and_labeled(self):
        config = json.loads(self.bundle()["config.json"])
        self.assertEqual(config["cameras"][0]["name"], "cam_1")
        self.assertNotIn("Front Porch", json.dumps(config))
        self.assertEqual(config["unifi_username"], "[REDACTED]")
        self.assertEqual(config["cameras"][0]["url"], "[REDACTED_URL]")
        self.assertEqual(config["unifi_host"], "[REDACTED_HOST]")
        self.assertEqual(config["cameras"][1]["window_title"], "[REDACTED_WINDOW_TITLE]")
        for secret in ("hunter2", "abc123", "protect-admin", "asmith"):
            self.assertNotIn(secret, json.dumps(config))

    def test_readme_says_safe_but_review(self):
        readme = self.bundle()["README.txt"]
        for needle in ("safe to attach to a GitHub issue", "REVIEW IT FIRST", "config.json", "NOT sent anywhere", "~5 MB",
                       "signing keys"):
            self.assertIn(needle, readme)

    def test_logs_scrubbed_and_newest_first_kept(self):
        logs = self.bundle()["logs.txt"]
        self.assertIn("fresh line", logs)
        self.assertNotIn("10.12.34.56", logs)
        self.assertNotIn("Front Porch", logs)

    def test_log_tail_cap_and_rotated_backup(self):
        path = app_core.log_path()
        with open(path + ".1", "w", encoding="utf-8") as handle:
            handle.write("".join(f"old {i}\n" for i in range(100)))
        try:
            write_log(["new a", "new b"])
            lines = diagnostics._tail_lines(self.ctl)
            self.assertEqual((lines[0], lines[-1]), ("old 0", "new b"))         # small: the backup comes first
            lines = diagnostics._tail_lines(self.ctl, limit=40)
            self.assertEqual(lines[-2:], ["new a", "new b"])
            self.assertLessEqual(sum(len(l) + 1 for l in lines), 40)
            self.assertNotIn("old 0", lines)
            write_log([f"cur {i}" for i in range(50)])
            lines = diagnostics._tail_lines(self.ctl, limit=30)
            self.assertTrue(all(l.startswith("cur ") for l in lines))          # current log alone fills the cap
            self.assertEqual(lines[-1], "cur 49")
        finally:
            os.remove(path + ".1")

    def test_default_cap_is_about_five_megabytes(self):
        self.assertEqual(diagnostics.LOG_TAIL_BYTES, 5 * 1024 * 1024)

    def test_secrets_folders_never_read(self):
        source = open(os.path.join(ROOT, "diagnostics.py"), encoding="utf-8").read().lower()
        for banned in ("/secrets", "browser2onvif-signing", "import secret_store", "import onvif_credentials",
                       "find-generic-password", "security find", "glob.", "os.walk", "listdir"):
            self.assertFalse(banned in source, f"diagnostics.py must not reach {banned!r}")
        # Only two files are ever opened: the app log (and its .1 backup) for reading, and the saved zip for writing.
        self.assertEqual(source.count(" open("), 1)
        self.assertEqual(source.count("os.open("), 1)

    def test_cameras_json_never_written(self):
        path = app_core.config_path()
        existed = os.path.exists(path)
        before = open(path, "rb").read() if existed else None
        self.bundle()
        self.assertEqual(os.path.exists(path), existed)
        if existed:
            self.assertEqual(open(path, "rb").read(), before)

if __name__ == "__main__":
    unittest.main(verbosity=2)
