#!/usr/bin/env python3
"""Blue Iris + generic ONVIF/RTSP NVR integration tests (runs on Linux, no Mac or Blue Iris needed).

A small fake Blue Iris server speaks the real /json challenge/response login, so the MD5 handshake,
logout, camera matching, error handling and secret hygiene are exercised over real HTTP and HTTPS.
"""
import hashlib, http.client, http.server, json, os, re, socket, ssl, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-nvr-")
os.environ["HOME"] = TMP
sys.path[:0] = [ROOT]

import app_core, camera, netutil, onvif_server, rtsp_server, ui_server, unifi, nvr_integrations as nvr  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


PASSWORD = 'Bl-ue"Iris\\ p@ss $(x) é'
USER = "viewer"
CAM_SECRET = "camera-own-password"


class FakeBlueIris:
    """A tiny Blue Iris: POST /json with the login challenge, camlist, camconfig, sysconfig and logout."""

    def __init__(self, mode="ok", cert=None, key=None, user=USER, password=PASSWORD):
        self.mode, self.user, self.password = mode, user, password
        self.requests = []      # parsed JSON bodies, in order
        self.raw_bodies = []    # raw request text
        self.paths = []
        self.sessions = {}      # session -> authenticated?
        self.issued = []
        self.cams = [
            {"optionValue": "Index", "optionDisplay": "+Index"},
            {"optionValue": "@Index", "optionDisplay": "@Index"},
            {"optionValue": "driveway", "optionDisplay": "Driveway", "isEnabled": True, "isOnline": True, "ip": ""},
            {"optionValue": "radar", "optionDisplay": "Weather Radar", "isEnabled": True, "isOnline": False},
            {"optionValue": "porch", "optionDisplay": "Porch", "isEnabled": False, "isOnline": False},
        ]
        self.camconfig = {
            "driveway": {"ip": "192.168.1.30", "user": "camuser", "pwd": CAM_SECRET},
            "radar": {"ip": "192.168.1.200:8100", "user": "camuser", "pwd": CAM_SECRET},
            "porch": {"ip": "http://192.168.1.31/stream", "user": "camuser", "pwd": CAM_SECRET},
        }
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass

            def _send(self, code, payload, ctype="application/json", extra=None):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
                for k, v in (extra or {}).items(): self.send_header(k, v)
                self.end_headers(); self.wfile.write(body)

            def do_GET(self):
                outer.paths.append(("GET", self.path)); self._send(404, b"nope", "text/plain")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode()
                outer.paths.append(("POST", self.path)); outer.raw_bodies.append(raw)
                if outer.mode == "html": return self._send(200, b"<html>router login</html>", "text/html")
                if outer.mode == "redirect": return self._send(302, b"", "text/plain", {"Location": "http://127.0.0.1:9/steal"})
                if outer.mode == "http500": return self._send(500, b"boom", "text/plain")
                if outer.mode == "slow": time.sleep(1.5)
                body = json.loads(raw)
                outer.requests.append(body)
                cmd = body.get("cmd")
                if cmd == "login":
                    if "response" not in body:
                        session = hashlib.sha1(os.urandom(8)).hexdigest()[:12].upper()
                        outer.sessions[session] = False; outer.issued.append(session)
                        return self._send(200, {"result": "fail", "session": session})
                    session = body.get("session")
                    expect = hashlib.md5(f"{outer.user}:{session}:{outer.password}".encode()).hexdigest()
                    if session in outer.sessions and body.get("response") == expect:
                        outer.sessions[session] = True
                        return self._send(200, {"result": "success", "session": session,
                                                "data": {"system name": "Test BI", "version": "5.9.1.0", "admin": True}})
                    return self._send(200, {"result": "fail"})
                session = body.get("session")
                if not outer.sessions.get(session):
                    return self._send(200, {"result": "fail", "data": {"reason": "Not logged in"}})
                if cmd == "logout":
                    outer.sessions.pop(session, None)
                    return self._send(200, {"result": "success", "session": session})
                if cmd == "sysconfig":
                    if outer.mode == "noadmin": return self._send(200, {"result": "fail", "data": {"reason": "Admin required"}})
                    return self._send(200, {"result": "success", "data": {"version": "5.9.1.0", "name": "Test BI"}})
                if cmd == "camlist":
                    if outer.mode == "leak": return self._send(200, {"result": "fail", "data": {"reason": f"bad password {outer.password} for {session}"}})
                    return self._send(200, {"result": "success", "data": outer.cams})
                if cmd == "camconfig":
                    if outer.mode == "noadmin": return self._send(200, {"result": "fail", "data": {"reason": "Admin required"}})
                    return self._send(200, {"result": "success", "data": outer.camconfig.get(body.get("camera"), {})})
                return self._send(200, {"result": "fail", "data": {"reason": "unknown"}})

        class Quiet(http.server.ThreadingHTTPServer):
            daemon_threads = True
            def handle_error(self, request, client_address): pass

        self.httpd = Quiet(("127.0.0.1", 0), H)
        self.tls = bool(cert)
        if cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert, key)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown(); self.httpd.server_close()

    def cmds(self):
        return [r.get("cmd") for r in self.requests]


def connect(server, **kw):
    args = dict(host=server.host, username=USER, password=PASSWORD, use_https=server.tls, verify_tls=True, timeout=3.0)
    args.update(kw)
    return nvr.test_connection(**args)


def no_secret(blob, *secrets):
    text = blob if isinstance(blob, str) else json.dumps(blob)
    return all(s not in text for s in secrets if s)


# ---------------------------------------------------------------- address parsing
section("parse_host: Blue Iris address handling")
t = nvr.parse_host("192.168.1.50:81")
ok(t["base"] == "http://192.168.1.50:81" and t["display"] == "192.168.1.50:81" and not t["use_https"], "host:port -> http base URL")
ok(nvr.parse_host("192.168.1.50")["base"] == "http://192.168.1.50:81", "bare host defaults to Blue Iris' port 81")
ok(nvr.parse_host("bi.local", use_https=True)["base"] == "https://bi.local:443" and nvr.parse_host("bi.local", True)["display"] == "bi.local", "https defaults to 443 and hides it")
ok(nvr.parse_host("https://bi.local:8443/")["base"] == "https://bi.local:8443" and nvr.parse_host("https://bi.local:8443/")["use_https"], "explicit https:// wins and the trailing slash is dropped")
ok(nvr.parse_host("http://192.168.1.50:81", use_https=True)["scheme"] == "http", "explicit http:// wins over the HTTPS checkbox")
ok(nvr.parse_host("[fd00::5]:81")["base"] == "http://[fd00::5]:81", "IPv6 literal is bracketed")
for bad in ["", "   ", "ftp://x", "user:pw@192.168.1.50", "http://u:p@192.168.1.50", "192.168.1.50/json", "192.168.1.50?x=1", "a b", "bad_host!", "192.168.1.50:0", "192.168.1.50:99999", "0.0.0.0:81", "169.254.169.254", "224.0.0.1", "exa\nmple.com", "://", "http://"]:
    try:
        nvr.parse_host(bad); ok(False, f"parse_host rejects {bad!r}")
    except ValueError:
        ok(True, f"parse_host rejects {bad!r}")

# ---------------------------------------------------------------- login + camera list
section("Blue Iris login: MD5 challenge/response, camlist, logout")
bi = FakeBlueIris()
res = connect(bi)
ok(res["ok"] is True, f"test_connection succeeds ({res['message']})")
ok(bi.cmds()[:2] == ["login", "login"] and "response" not in bi.requests[0] and set(bi.requests[0]) == {"cmd"}, "first request is a bare {cmd: login}")
session = bi.issued[0]
expected = hashlib.md5(f"{USER}:{session}:{PASSWORD}".encode()).hexdigest()
ok(bi.requests[1] == {"cmd": "login", "session": session, "response": expected}, "second login sends md5(user:session:password) with the issued session")
ok(all(p == ("POST", "/json") for p in bi.paths), "every request is POST /json")
ok(bi.cmds()[-1] == "logout" and bi.requests[-1] == {"cmd": "logout", "session": session} and session not in bi.sessions, "logs out cleanly with the session")
ok(all(PASSWORD not in raw for raw in bi.raw_bodies), "the plaintext password is never sent")
ok(all(r.get("session") == session for r in bi.requests[1:]), "every authenticated call carries the session")
ok(res["server"] == {"name": "Test BI", "version": "5.9.1.0"} and "version 5.9.1.0" in res["message"], "server name and version reported")
ok(res["camera_count"] == 3 and [c["short"] for c in res["cameras"]] == ["driveway", "radar", "porch"], "camera list skips the Index/@Index group entries")
by = {c["short"]: c for c in res["cameras"]}
ok(by["driveway"]["ip"] == "192.168.1.30" and by["radar"]["ip"] == "192.168.1.200" and by["porch"]["ip"] == "192.168.1.31", "camera IPs read from camconfig (port and URL parts stripped)")
ok(by["driveway"]["enabled"] is True and by["porch"]["enabled"] is False and by["radar"]["online"] is False, "enabled/online flags kept")
ok(set(by["driveway"]) == {"short", "name", "ip", "enabled", "online"}, "only short/name/ip/enabled/online are kept per camera")
ok(no_secret(res, PASSWORD, CAM_SECRET, "camuser", session, expected), "result holds no password, camera credentials, session or hash")
ok(bi.cmds().count("camconfig") == 3 and "sysconfig" in bi.cmds(), "sysconfig + one camconfig per camera without an address")

section("Blue Iris errors")
bi_bad = FakeBlueIris(password="something-else")
res = connect(bi_bad)
ok(res["ok"] is False and "rejected the user name or password" in res["message"] and res["cameras"] == [], "wrong password -> clear failure")
ok(no_secret(res, PASSWORD, "something-else") and all(PASSWORD not in r for r in bi_bad.raw_bodies), "failure message leaks nothing")
res = connect(bi, password="")
ok(res["ok"] is False and "No password was typed or saved" in res["message"], "empty password explains itself")
res = connect(bi, username="  ")
ok(res["ok"] is False and "user name" in res["message"], "empty user name rejected before any request")
n = len(bi.requests); res = connect(bi, host="user:pw@192.168.1.50"); ok(res["ok"] is False and len(bi.requests) == n, "bad address rejected before any request")
bi_html = FakeBlueIris(mode="html"); res = connect(bi_html)
ok(res["ok"] is False and "not like Blue Iris" in res["message"], "a non-Blue-Iris web server is recognised")
bi_500 = FakeBlueIris(mode="http500"); res = connect(bi_500)
ok(res["ok"] is False and "HTTP 500" in res["message"], "HTTP 500 reported")
sink_hits = []
class Sink(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self): sink_hits.append(1); self.send_response(200); self.end_headers()
bi_redirect = FakeBlueIris(mode="redirect"); res = connect(bi_redirect)
ok(res["ok"] is False and "redirect refused" in res["message"] and not sink_hits, "redirects are refused, never followed")
dead = free_port(); res = nvr.test_connection(f"127.0.0.1:{dead}", USER, PASSWORD, timeout=2)
ok(res["ok"] is False and "Nothing is listening" in res["message"], "connection refused -> friendly message")
bi_slow = FakeBlueIris(mode="slow"); t0 = time.monotonic(); res = connect(bi_slow, timeout=0.3)
ok(res["ok"] is False and "did not answer in time" in res["message"] and time.monotonic() - t0 < 1.4, "a hung server times out")
bi_noadmin = FakeBlueIris(mode="noadmin"); res = connect(bi_noadmin)
ok(res["ok"] is True and res["camera_count"] == 3 and all(c["ip"] == "" for c in res["cameras"]), "non-admin account: camera list works, addresses just stay empty")
bi_leak = FakeBlueIris(mode="leak"); res = connect(bi_leak)
ok(res["ok"] is False and "camlist" in res["message"] and no_secret(res["message"], PASSWORD, *bi_leak.issued), "server error text is scrubbed of password and session")
ok(bi_leak.cmds()[-1] == "logout", "logout still happens after a failed command")
res = nvr.test_connection(bi.host, USER, PASSWORD, timeout=3, budget=0.0)
ok(res["ok"] is False, "an exhausted time budget fails cleanly instead of hanging")
bi_big = FakeBlueIris(); bi_big.cams = bi_big.cams + [{"optionValue": f"c{i}", "optionDisplay": f"Cam {i}"} for i in range(80)]
bi_big.camconfig = {f"c{i}": {"ip": f"192.168.2.{i + 1}"} for i in range(80)}
res = connect(bi_big)
ok(res["ok"] and res["camera_count"] == 83 and res["partial"] is True and bi_big.cmds().count("camconfig") <= nvr.MAX_CAMERAS, "more than 64 cameras: capped camconfig calls, marked partial")

section("Blue Iris over HTTPS")
key, crt = os.path.join(TMP, "bi.key"), os.path.join(TMP, "bi.pem")
subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key, "-out", crt,
                "-subj", "/CN=localhost", "-days", "2"], check=True, capture_output=True)
bi_tls = FakeBlueIris(cert=crt, key=key)
res = connect(bi_tls, verify_tls=True)
ok(res["ok"] is False and "certificate" in res["message"] and "self-signed" in res["message"], "self-signed certificate is refused by default")
res = connect(bi_tls, verify_tls=False)
ok(res["ok"] is True and res["camera_count"] == 3, "turning off Verify certificate accepts a self-signed one")
res = connect(bi_tls, host=f"https://{bi_tls.host}", use_https=False, verify_tls=False)
ok(res["ok"] is True, "an https:// address works even with the checkbox off")
res = nvr.test_connection(bi.host, USER, PASSWORD, use_https=True, verify_tls=False, timeout=2)
ok(res["ok"] is False and "secure connection" in res["message"], "HTTPS toward a plain-HTTP server -> clear message")

# ---------------------------------------------------------------- matching
section("matching Browser2ONVIF cameras to Blue Iris cameras")
bicams = connect(bi)["cameras"]
mine = [{"id": "a", "name": "Radar Page", "ip": "192.168.1.200"}, {"id": "b", "name": "Weather Radar", "ip": ""},
        {"id": "c", "name": "Flight Map", "ip": "192.168.1.201"}, {"id": "d", "name": "Porch", "ip": "192.168.1.99"}]
m = {x["camera_id"]: x for x in nvr.match_cameras(bicams, mine)}
ok(m["a"]["short"] == "radar" and m["a"]["matched_by"] == "ip", "matched by IP address first")
ok(m["b"]["short"] == "radar" and m["b"]["matched_by"] == "name", "matched by display name when the camera has no address yet")
ok("c" not in m, "a camera Blue Iris does not have is not matched")
ok(m["d"]["short"] == "porch" and m["d"]["matched_by"] == "name", "name match ignores case and punctuation; IP mismatch falls back to name")
ok(nvr.match_cameras([], mine) == [] and nvr.match_cameras(bicams, []) == [], "empty inputs match nothing")
ok(nvr.suggested_short_name("Weather Radar #2!") == "WeatherRadar2" and nvr.suggested_short_name("!!!") == "B2OCam" and len(nvr.suggested_short_name("x" * 99)) == 16, "short names are alphanumeric and bounded")

# ---------------------------------------------------------------- Keychain + settings
section("Keychain + settings: the password never touches the settings file")
calls, store = [], {}
def fake_run(args, **kw):
    calls.append((list(args), kw.get("input")))
    if args[:2] == [unifi.SECURITY, "-i"]:
        mm = re.search(r"-a (\S+) -X ([0-9a-f]+)", kw["input"]); store[mm.group(1)] = bytes.fromhex(mm.group(2)).decode()
        return subprocess.CompletedProcess(args, 0, "", "")
    if "find-generic-password" in args:
        acct = args[args.index("-a") + 1]
        return subprocess.CompletedProcess(args, 0 if acct in store else 44, store.get(acct, "") + "\n", "")
    if "delete-generic-password" in args:
        store.pop(args[args.index("-a") + 1], None); return subprocess.CompletedProcess(args, 0, "", "")
    return subprocess.CompletedProcess(args, 1, "", "")
real_run = subprocess.run
subprocess.run = fake_run
try:
    ok(nvr.KEYCHAIN_ACCOUNT == "blueiris_password" and unifi.SERVICE == "Browser2ONVIF", "Keychain account blueiris_password, service Browser2ONVIF")
    ok(nvr.save_password(PASSWORD) == (True, ""), "save_password succeeds")
    ok(store.get("blueiris_password") == PASSWORD and nvr.load_password() == PASSWORD, "password round-trips (quotes, backslash, $(), unicode)")
    ok(all(PASSWORD not in " ".join(c[0]) and PASSWORD.encode().hex() not in " ".join(c[0]) for c in calls), "the password is never a command-line argument")
    ok(any(c[0] == [unifi.SECURITY, "-i"] and PASSWORD.encode().hex() in (c[1] or "") and "-a blueiris_password" in c[1] and "-s Browser2ONVIF" in c[1] for c in calls), "it is sent on stdin to 'security -i' under the right service/account")
    ok(nvr.save_password("") == (True, "") and "blueiris_password" not in store and nvr.load_password() == "", "empty password deletes the Keychain item")
finally:
    subprocess.run = real_run

cfg = {"cameras": [{"id": "x", "name": "Cam", "url": "https://example.com"}], "start_on_open": True, "unifi_host": "192.168.1.1"}
before = json.dumps(cfg["cameras"])
cur = nvr.settings_from_config(cfg)
ok(cur == {"host": "", "username": "", "use_https": False, "verify_tls": True, "has_password": False}, "empty settings defaults")
vals = nvr.clean_settings({"host": "https://192.168.1.50:8443/", "username": "  viewer\n", "verify_tls": False, "password": "ignored"}, cur)
ok(vals == {"host": "192.168.1.50:8443", "username": "viewer", "use_https": True, "verify_tls": False}, "clean_settings normalises the address, folds https:// into the flag, drops control characters")
nvr.apply_settings(cfg, vals)
ok(set(cfg) - {"cameras", "start_on_open", "unifi_host"} == {"blueiris_host", "blueiris_username", "blueiris_https", "blueiris_verify_tls"}, "only blueiris_* keys are added to the settings")
ok(json.dumps(cfg["cameras"]) == before and cfg["unifi_host"] == "192.168.1.1", "camera entries and UniFi settings are untouched")
ok(set(nvr.settings_from_config(cfg)) == {"host", "username", "use_https", "verify_tls", "has_password"} and "password" not in nvr.settings_from_config(cfg), "settings view never contains a password")
try:
    nvr.clean_settings({"host": "bad host"}, cur); ok(False, "clean_settings rejects a bad address")
except ValueError:
    ok(True, "clean_settings rejects a bad address")
ok(nvr.clean_settings({}, vals) == vals and nvr.clean_settings({"host": ""}, vals)["host"] == "", "missing keys keep values; an empty host clears it")

# ---------------------------------------------------------------- generic configs vs the real servers
section("generic ONVIF/RTSP URLs match what Browser2ONVIF really serves")
class Cam:
    def __init__(self):
        self.name = "Test Cam"; self.advertised_ip = "127.0.0.1"; self.fps = 15
        self.onvif_port = free_port(); self.rtsp_port = free_port()
        self.endpoint = "urn:uuid:00000000-0000-0000-0000-000000000001"; self.mac = "02:00:00:00:00:01"; self.serial = "t1"
        self.device_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/device_service"
        self.media_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/media_service"
        self.rtsp_url = f"rtsp://127.0.0.1:{self.rtsp_port}/live"; self.latest_jpeg = b"\xff\xd8realish\xff\xd9"
cam = Cam(); lines = []
onvif = onvif_server.OnvifServer(cam, lines.append); onvif.start()
rtsp = rtsp_server.RtspServer(cam.rtsp_port, "127.0.0.1", lines.append); rtsp.fps = 15; rtsp.start()
time.sleep(0.3)
cfg1 = nvr.camera_config({"id": "c1", "name": "Test Cam", "ip": "127.0.0.1", "onvif_port": cam.onvif_port, "rtsp_port": cam.rtsp_port, "fps": 15})
ok(cfg1["onvif_url"] == cam.device_xaddr and cfg1["rtsp_url"] == cam.rtsp_url, "ONVIF and RTSP URLs equal what the real servers advertise")
with urllib.request.urlopen(cfg1["snapshot_url"], timeout=3) as resp:
    snap = resp.read(); snap_type = resp.headers["Content-Type"]
ok(snap == cam.latest_jpeg and snap_type == "image/jpeg", "snapshot URL really serves the JPEG")
with urllib.request.urlopen(cfg1["onvif_url"], timeout=3) as resp:
    ok(resp.status == 200 and cfg1["rtsp_url"] in resp.read().decode(), "ONVIF URL answers and names the RTSP URL")
body = b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"/></s:Body></s:Envelope>'
sreq = urllib.request.Request(cam.media_xaddr, data=body, headers={"Content-Type": 'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/media/wsdl/GetStreamUri"'})
with urllib.request.urlopen(sreq, timeout=3) as resp:
    soap = resp.read().decode()
ok(f"<tt:Uri>{cfg1['rtsp_url']}</tt:Uri>" in soap, "ONVIF GetStreamUri returns exactly the RTSP URL in the config")
sreq = urllib.request.Request(cam.media_xaddr, data=body.replace(b"GetStreamUri", b"GetSnapshotUri"), headers={"Content-Type": 'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/media/wsdl/GetSnapshotUri"'})
with urllib.request.urlopen(sreq, timeout=3) as resp:
    ok(f"<tt:Uri>{cfg1['snapshot_url']}</tt:Uri>" in resp.read().decode(), "ONVIF GetSnapshotUri returns exactly the snapshot URL in the config")
s = socket.create_connection(("127.0.0.1", cam.rtsp_port), timeout=3)
s.sendall(f"DESCRIBE {cfg1['rtsp_url']} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode()); reply = s.recv(4096).decode("latin-1"); s.close()
ok(reply.startswith("RTSP/1.0 200") and "H264" in reply, "RTSP DESCRIBE on the config's URL answers 200 with H264")
ok(cfg1["stream_path"] == "/live" and cfg1["video"] == {"codec": "H.264", "width": camera.WIDTH, "height": camera.HEIGHT, "fps": 15}, "stream path and video facts come from the real code")
ok(re.search(r'rtsp://\{self\.advertised_ip\}:\{self\.rtsp_port\}/live"', open(os.path.join(ROOT, "camera.py")).read()) is not None
   and nvr.RTSP_PATH == "/live" and nvr.ONVIF_PATH == "/onvif/device_service" and nvr.SNAPSHOT_PATH == "/snapshot.jpg"
   and (nvr.DEFAULT_WIDTH, nvr.DEFAULT_HEIGHT) == (camera.WIDTH, camera.HEIGHT), "constants match camera.py / onvif_server.py source")
onvif.stop(); rtsp.stop()

section("configs and presets")
info = {"id": "c1", "name": "Weather Radar", "ip": "192.168.1.200", "onvif_port": 8100, "rtsp_port": 8600, "width": 1280, "height": 720, "fps": 10}
c = nvr.camera_config(info)
ok(c["ready"] is True and c["note"] == "" and c["host"] == "192.168.1.200", "a running camera is ready")
ok(c["onvif_url"] == "http://192.168.1.200:8100/onvif/device_service" and c["rtsp_url"] == "rtsp://192.168.1.200:8600/live" and c["snapshot_url"] == "http://192.168.1.200:8100/snapshot.jpg", "exact URLs")
ok(c["preset_order"] == ["blueiris", "frigate", "synology", "scrypted", "homeassistant", "vlc"] and set(c["presets"]) == set(c["preset_order"]), "all six presets, in order")
bif = {f["label"]: f["value"] for f in c["presets"]["blueiris"]["fields"]}
ok(bif["IP address"] == "192.168.1.200" and bif["Discovery / ONVIF port"] == "8100" and bif["RTSP port"] == "8600" and bif["Make"] == "Generic/ONVIF"
   and bif["Model"] == "*RTSP H.264/H.265/MJPG/MPEG4" and bif["Main stream path"] == "/live" and bif["Short name"] == "WeatherRadar" and bif["Display name"] == "Weather Radar", "Blue Iris preset fields")
ok(any("Find/inspect" in step for step in c["presets"]["blueiris"]["steps"]), "Blue Iris steps mention Find/inspect")
fr = c["presets"]["frigate"]["blocks"][0]["text"]
ok(fr.startswith("cameras:\n  weather_radar:\n") and "- path: rtsp://192.168.1.200:8600/live" in fr and "width: 1280" in fr and "height: 720" in fr and "fps: 10" in fr and "preset-rtsp-generic" in fr, "Frigate YAML block")
def parse_yaml_lite(text):
    """Enough YAML to prove the indentation is consistent: returns the key paths."""
    stack, paths = [], []
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("#"): continue
        indent = len(line) - len(line.lstrip(" "))
        assert indent % 2 == 0 and "\t" not in line, f"bad indent: {line!r}"
        while stack and stack[-1][0] >= indent: stack.pop()
        key = line.strip().lstrip("- ").split(":", 1)[0]
        stack.append((indent, key)); paths.append(".".join(k for _, k in stack))
    return paths
paths = parse_yaml_lite(fr)
ok("cameras.weather_radar.ffmpeg.inputs.path" in paths and "cameras.weather_radar.detect.fps" in paths, "Frigate YAML has a consistent structure")
g = c["presets"]["frigate"]["blocks"][1]["text"]
ok("go2rtc:" in g and "      - rtsp://192.168.1.200:8600/live" in g and "rtsp://127.0.0.1:8554/weather_radar" in g and "preset-rtsp-restream" in g, "Frigate go2rtc variant")
ok("cameras.weather_radar.ffmpeg.inputs.path" in parse_yaml_lite(g) and "go2rtc.streams.weather_radar" in parse_yaml_lite(g), "go2rtc YAML structure")
fr2 = nvr.camera_config({**info, "fps": 24, "width": 1280, "height": 720})["presets"]["frigate"]["blocks"][0]["text"]
ok("fps: 24" in fr2, "Frigate fps follows the camera's frame rate")
sy = {f["label"]: f["value"] for f in c["presets"]["synology"]["fields"]}
ok(sy["Brand"] == "[ONVIF]" and sy["IP address"] == "192.168.1.200" and sy["Port"] == "8100" and sy["RTSP path"] == "/live" and sy["RTSP port"] == "8600", "Synology fields")
sc = {f["label"]: f["value"] for f in c["presets"]["scrypted"]["fields"]}
ok(sc["ONVIF plugin: IP address"] == "192.168.1.200:8100" and sc["RTSP plugin: RTSP stream URL"] == c["rtsp_url"], "Scrypted fields")
ha = {f["label"]: f["value"] for f in c["presets"]["homeassistant"]["fields"]}
ok(ha["ONVIF host"] == "192.168.1.200" and ha["ONVIF port"] == "8100" and ha["Generic Camera: stream source"] == c["rtsp_url"] and ha["Generic Camera: still image URL"] == c["snapshot_url"], "Home Assistant fields")
vl = c["presets"]["vlc"]
ok(vl["fields"][0]["value"] == c["rtsp_url"] and vl["blocks"][0]["text"] == f"ffplay -rtsp_transport tcp {c['rtsp_url']}" and vl["blocks"][1]["text"] == f"vlc {c['rtsp_url']}", "VLC / ffplay commands")
every_text = json.dumps(c)
ok("/stream" not in every_text and "onvif/snapshot" not in every_text, "no invented endpoints (/stream) are advertised")
stopped = nvr.camera_config({**info, "ip": ""})
ok(stopped["ready"] is False and stopped["host"] == "CAMERA_IP" and "rtsp://CAMERA_IP:8600/live" == stopped["rtsp_url"] and "not running" in stopped["note"], "a stopped camera uses a CAMERA_IP placeholder and says so")
ok(nvr.camera_config({**info, "ip": "evil\nhost;rm -rf /"})["host"] == "CAMERA_IP", "a malformed address never reaches the configs")
nasty = nvr.camera_config({**info, "name": "x: [y]\n  injected: true\n# z"})
ftxt = nasty["presets"]["frigate"]["blocks"][0]["text"]
ok(ftxt.splitlines()[1] == "  x_y_injected_true_z:" and len(ftxt.splitlines()) == len(fr.splitlines()) and not any(l.lstrip().startswith(("injected", "#")) for l in ftxt.splitlines()), "camera names cannot inject YAML keys or comments")
ok(len(nvr.build_configs([info, {**info, "id": "c2", "name": "Other"}])) == 2 and [x["name"] for x in nvr.build_configs([info, {**info, "id": "c2", "name": "Other"}], "other")] == ["Other"], "build_configs filters by name (case-insensitive)")
ok([x["id"] for x in nvr.build_configs([info], "C1")] == ["c1"], "build_configs filters by id")
try:
    nvr.build_configs([info], "missing"); ok(False, "unknown camera -> LookupError")
except LookupError:
    ok(True, "unknown camera -> LookupError")

# ---------------------------------------------------------------- HTTP API
section("/api/nvr/... through the real Handler")
class FakeRuntime:
    def __init__(self, spec, log):
        self.spec, self.log = spec, log; self.state = "stopped"; self.detail = ""; self.advertised_ip = ""
        self.onvif_port = self.rtsp_port = self.cdp_port = 0; self.device_xaddr = self.rtsp_url = ""
        self.latest_jpeg = b""; self.frames = 0; self.owns_alias = False; self.alias_iface = ""
    def start(self, discovery, ip, owns, iface):
        self.advertised_ip, self.owns_alias, self.alias_iface = ip, owns, iface
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"
        self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"; self.state = "running"; self.latest_jpeg = b"\xff\xd8x\xff\xd9"
    def stop(self, discovery, release_alias=True):
        self.state = "stopped"; self.latest_jpeg = b""
camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
netutil.reusable_addresses = lambda iface, ip, n: ["192.168.1.200", "192.168.1.201"][:n]
netutil.remove_aliases = lambda iface, ips: (True, "")

ctl = ui_server.Controller()
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok123", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"

def req(method, path, body=None, auth=True, headers=None):
    r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth: r.add_header("X-Auth-Token", "tok123")
    if body is not None: r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items(): r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp: return resp.status, resp.read()
    except urllib.error.HTTPError as e: return e.code, e.read()

def jreq(*a, **k):
    status, raw = req(*a, **k)
    try: return status, json.loads(raw)
    except ValueError: return status, {"raw": raw.decode(errors="replace")}

api_calls = []
store.clear(); subprocess.run = fake_run
try:
    s1, a1 = jreq("POST", "/api/cameras", {"name": "Weather Radar", "url": "https://example.com/radar"})
    s2, a2 = jreq("POST", "/api/cameras", {"name": "Flight Map", "url": "https://example.com/map"})
    ok(s1 == 201 and s2 == 201, "two cameras added")
    jreq("POST", "/api/cameras/start-all"); time.sleep(0.6)
    cams_before = json.dumps(json.load(open(app_core.config_path()))["cameras"], sort_keys=True)
    state_before = json.loads(req("GET", "/api/state")[1])
    net_before = [(c["ip"], c["ports"], c["onvif_url"], c["rtsp_url"]) for c in state_before["cameras"]]

    section("auth, origin and host guards")
    for method, path in [("GET", "/api/nvr/blueiris/config"), ("GET", "/api/nvr/configs"), ("POST", "/api/nvr/blueiris/config"), ("POST", "/api/nvr/blueiris/test")]:
        ok(req(method, path, {} if method == "POST" else None, auth=False)[0] == 401, f"{method} {path} needs the token")
        ok(req(method, path, {} if method == "POST" else None, auth=False, headers={"X-Auth-Token": "wrong"})[0] == 401, f"{method} {path} rejects a wrong token")
    ok(req("POST", "/api/nvr/blueiris/test", {}, headers={"Origin": "http://evil.example"})[0] == 403, "cross-origin POST is refused")
    ok(req("GET", "/api/nvr/configs", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403, "cross-site GET is refused")
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
    conn.request("GET", "/api/nvr/configs", headers={"X-Auth-Token": "tok123", "Host": "evil.example"}); r = conn.getresponse(); r.read(); conn.close()
    ok(r.status == 403, "a rebinding Host header is refused")
    ok(req("POST", "/api/nvr/blueiris/config", None)[0] == 200, "empty POST body is treated as no change")
    ok(req("DELETE", "/api/nvr/blueiris/config")[0] == 404 and req("PUT", "/api/nvr/configs", {})[0] == 404, "no other verbs on the NVR routes")
    ok(req("GET", "/api/nvr/blueiris/nope")[0] == 404, "unknown NVR route -> 404")

    section("GET/POST /api/nvr/blueiris/config")
    s, d = jreq("GET", "/api/nvr/blueiris/config")
    ok(s == 200 and d == {"host": "", "username": "", "use_https": False, "verify_tls": True, "has_password": False}, "fresh config")
    ok(jreq("POST", "/api/nvr/blueiris/config", {"host": "user:pw@192.168.1.50"})[0] == 400, "bad address -> 400")
    ok(jreq("POST", "/api/nvr/blueiris/config", {"host": "192.168.1.50:81/x"})[0] == 400, "path in address -> 400")
    ok(json.load(open(app_core.config_path())).get("blueiris_host") in (None, ""), "a rejected save changes nothing")
    s, d = jreq("POST", "/api/nvr/blueiris/config", {"host": "http://192.168.1.50:81", "username": "viewer", "password": PASSWORD, "use_https": False})
    ok(s == 200 and d == {"host": "192.168.1.50:81", "username": "viewer", "use_https": False, "verify_tls": True, "has_password": True}, "save returns the normalised config with has_password")
    ok(PASSWORD not in json.dumps(d) and "password" not in d, "the response never carries the password")
    ok(store.get("blueiris_password") == PASSWORD, "password went to the Keychain (account blueiris_password)")
    disk = open(app_core.config_path()).read()
    ok(PASSWORD not in disk and json.load(open(app_core.config_path()))["blueiris_password_saved"] is True and oct(os.stat(app_core.config_path()).st_mode & 0o777) == "0o600", "cameras.json holds no password, only the saved flag, and stays 0600")
    ok(json.dumps(json.load(open(app_core.config_path()))["cameras"], sort_keys=True) == cams_before, "camera entries are byte-for-byte unchanged by saving")
    s, d = jreq("POST", "/api/nvr/blueiris/config", {"username": "viewer2"})
    ok(d["username"] == "viewer2" and d["host"] == "192.168.1.50:81" and d["has_password"] and store["blueiris_password"] == PASSWORD, "omitting the password keeps the saved one")
    s, d = jreq("POST", "/api/nvr/blueiris/config", {"host": "192.168.1.50:81", "username": "viewer", "password": ""})
    ok(d["has_password"] is True, "an empty password field keeps the saved one")
    s, d = jreq("GET", "/api/nvr/blueiris/config")
    ok(d["host"] == "192.168.1.50:81" and d["has_password"] is True and "blueiris" in json.loads(req("GET", "/api/state")[1]), "GET config and /api/state both expose the settings")
    ok(PASSWORD not in req("GET", "/api/state")[1].decode(), "/api/state never carries the password")

    section("POST /api/nvr/blueiris/test")
    bi_api = FakeBlueIris()
    ctl.config["blueiris_host"] = ""   # prove the body alone is enough
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"host": bi_api.host, "username": USER, "password": PASSWORD})
    ok(s == 200 and d["ok"] is True and d["camera_count"] == 3 and d["server"]["version"] == "5.9.1.0", f"test with a typed password works ({d.get('message')})")
    ok(bi_api.cmds()[-1] == "logout" and not any(bi_api.sessions.values()), "the API test logs out of Blue Iris")
    ok(json.load(open(app_core.config_path())).get("blueiris_host") == "192.168.1.50:81" and json.load(open(app_core.config_path())).get("blueiris_username") == "viewer", "a test saves nothing (the saved host and user are unchanged)")
    matched = {m["camera_id"]: m for m in d["matches"]}
    ok(matched[a1["id"]]["short"] == "radar" and matched[a1["id"]]["matched_by"] == "ip", "running camera matched to Blue Iris by IP (192.168.1.200 -> radar)")
    ok(a2["id"] not in matched and d["unmatched"] == [a2["id"]], "the camera Blue Iris lacks is reported unmatched")
    ok(no_secret(d, PASSWORD, CAM_SECRET, "camuser", *bi_api.issued), "the test result carries no secret")
    ok(any("Blue Iris:" in line and "Connected to Test BI" in line for line in ctl.logs), "a connection summary is logged")
    ok(no_secret("\n".join(ctl.logs), PASSWORD, CAM_SECRET, *bi_api.issued, hashlib.md5(f"{USER}:{bi_api.issued[0]}:{PASSWORD}".encode()).hexdigest()), "logs never contain the password, a session token or the MD5 hash")
    ok(no_secret(open(app_log := app_core.log_path()).read(), PASSWORD, *bi_api.issued), "the on-disk log has no secrets either")
    ctl.config["blueiris_host"] = bi_api.host; ctl.config["blueiris_username"] = USER; ctl.config["blueiris_password_saved"] = True
    n = len(bi_api.requests)
    s, d = jreq("POST", "/api/nvr/blueiris/test", {})
    ok(s == 200 and d["ok"] is True, "with no body the saved host, user and Keychain password are used")
    ok(bi_api.requests[n + 1]["response"] == hashlib.md5(f"{USER}:{bi_api.issued[-1]}:{PASSWORD}".encode()).hexdigest(), "the Keychain password produced the right hash")
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"password": "wrong-one"})
    ok(s == 200 and d["ok"] is False and "rejected" in d["message"] and "wrong-one" not in json.dumps(d), "a typed password overrides the saved one (and failure is reported, not raised)")
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"host": ""})
    ok(s == 400 and "address" in d["error"], "no address -> 400")
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"host": "bad host!"})
    ok(s == 400, "malformed address -> 400")
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"username": ""})
    ok(s == 400 and "user name" in d["error"], "no user name -> 400")
    s, d = jreq("POST", "/api/nvr/blueiris/test", {"host": f"127.0.0.1:{free_port()}"})
    ok(s == 200 and d["ok"] is False and d["matches"] == [], "unreachable server -> ok:false with a message")

    section("GET /api/nvr/configs")
    s, d = jreq("GET", "/api/nvr/configs")
    ok(s == 200 and [c["name"] for c in d["cameras"]] == ["Weather Radar", "Flight Map"], "all cameras listed")
    c0, c1 = d["cameras"]
    ok(c0["ready"] and c0["host"] == "192.168.1.200" and c0["onvif_port"] == 8100 and c0["rtsp_port"] == 8600 and c1["onvif_port"] == 8101 and c1["rtsp_port"] == 8601, "addresses and ports follow the running cameras (8100+i / 8600+i)")
    st = json.loads(req("GET", "/api/state")[1])["cameras"]
    ok(c0["onvif_url"] == st[0]["onvif_url"] and c0["rtsp_url"] == st[0]["rtsp_url"] and c1["onvif_url"] == st[1]["onvif_url"] and c1["rtsp_url"] == st[1]["rtsp_url"], "URLs are identical to the ones shown on the camera cards")
    s, d = jreq("GET", "/api/nvr/configs?camera=flight%20map")
    ok(s == 200 and [c["name"] for c in d["cameras"]] == ["Flight Map"], "?camera=<name> filters (case-insensitive)")
    s, d = jreq("GET", f"/api/nvr/configs?camera={a1['id']}")
    ok(s == 200 and d["cameras"][0]["id"] == a1["id"], "?camera=<id> filters")
    ok(jreq("GET", "/api/nvr/configs?camera=nope")[0] == 404, "unknown camera -> 404")
    jreq("POST", f"/api/cameras/{a2['id']}/stop"); time.sleep(0.4)
    s, d = jreq("GET", "/api/nvr/configs?camera=Flight%20Map")
    ok(d["cameras"][0]["ready"] is False and d["cameras"][0]["host"] == "CAMERA_IP" and d["cameras"][0]["onvif_port"] == 8101, "a stopped camera still gets its ports, with a placeholder address")

    section("nothing else changed")
    ok(json.dumps(json.load(open(app_core.config_path()))["cameras"], sort_keys=True) == cams_before, "cameras.json camera entries unchanged after saves, tests and config reads")
    st_after = json.loads(req("GET", "/api/state")[1])
    ok([(c["ip"], c["ports"]) for c in st_after["cameras"][:1]] == [(c[0], c[1]) for c in net_before[:1]], "no IP/port settings were touched")
    ok(req("POST", "/api/unifi/save", {"host": "192.168.1.1", "username": "admin", "password": "", "api_key": ""})[0] == 200, "existing /api/unifi/save still works")
    s, d = jreq("POST", "/api/unifi/reset-pin", {"host": "192.168.1.1"})
    ok(s == 200 and "message" in d, "existing /api/unifi/reset-pin still works")
    ok(req("POST", "/api/unifi/check", {"host": "http://192.168.1.1"})[0] == 400, "existing /api/unifi/check still refuses a non-https console")
    cfg_disk = open(app_core.config_path()).read()
    ok(no_secret(cfg_disk, PASSWORD, "wrong-one"), "cameras.json never contains any password")
finally:
    subprocess.run = real_run

# ---------------------------------------------------------------- source hygiene / UI
section("source: UniFi routes untouched, no secrets in code, UI is XSS-safe")
srv_src = open(os.path.join(ROOT, "ui_server.py")).read()
for route in ('"/api/unifi/save"', '"/api/unifi/check"', '"/api/unifi/reset-pin"'):
    ok(srv_src.count(f"if path == {route}:") == 1, f"route {route} still defined exactly once")
ok(srv_src.count('"/api/nvr/') == 4 and "/api/nvr/blueiris/config" in srv_src and "/api/nvr/blueiris/test" in srv_src and "/api/nvr/configs" in srv_src, "four /api/nvr routes (config GET+POST, test, configs)")
nvr_src = open(os.path.join(ROOT, "nvr_integrations.py")).read()
code_only = "\n".join(l for l in nvr_src.splitlines() if not l.strip().startswith("#"))
ok(not re.search(r"log\w*\(.*(password|session|digest|_hash)", code_only, re.I), "nvr_integrations never logs password/session/hash")
ok("print(" not in nvr_src and "logging" not in nvr_src, "nvr_integrations has no print or logging calls")
ok("_create_unverified_context" not in nvr_src and "verify_tls" in nvr_src, "TLS verification is on unless explicitly turned off")
ok("nvr_integrations.py" in open(os.path.join(ROOT, "build_app.sh")).read(), "build_app.sh bundles nvr_integrations.py")
leak = re.findall(r"/Users/[A-Za-z]|(?<![\w.])(?:10|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\.\d+|com\.(?!browser2onvif)[a-z]+\.browser2onvif", nvr_src)
ok(not leak, "nvr_integrations.py has no personal data")

html = open(os.path.join(ROOT, "ui", "index.html")).read()
js = open(os.path.join(ROOT, "ui", "app.js")).read()
css = open(os.path.join(ROOT, "ui", "styles.css")).read()
ok('data-view="nvrs"' in html and "<span>NVRs</span>" in html and 'data-view="unifi"' not in html and 'id="view-nvrs"' in html and "<h1>NVRs</h1>" in html, "sidebar item renamed to NVRs")
tabs = re.findall(r'data-nvr-tab="(\w+)"', html)
ok(tabs == ["unifi", "blueiris", "generic"] and re.search(r'class="active" aria-selected="true"[^>]*data-nvr-tab="unifi"', html), "three sub-tabs, UniFi Protect first and active")
ok(all(f'id="{i}"' in html for i in ["unifiForm", "unifiHost", "unifiUser", "unifiPassword", "unifiKey", "unifiSave", "unifiCheck", "unifiResetPin", "unifiResult", "pwBadge", "keyBadge"]), "every UniFi form control is still there")
unifi_form = re.search(r'<form id="unifiForm".*?</form>', html, re.S).group(0)
ok("192.168.1.1" in unifi_form and "Reset Pinned Certificate" in unifi_form and 'data-toggle="unifiKey"' in unifi_form, "UniFi form content intact")
ok(all(f'id="{i}"' in html for i in ["biForm", "biHost", "biUser", "biPassword", "biHttps", "biVerify", "biSave", "biTest", "biResult", "biStatus", "biCameras", "nvrCamera", "nvrCopyGrid", "nvrPresetTabs", "nvrPreset", "nvrNote"]), "Blue Iris and Generic controls exist")
ok('placeholder="192.168.1.50:81"' in html and 'data-toggle="biPassword"' in html and 'id="biPassword" type="password"' in html, "example placeholder address, masked password with an eye toggle")
ok('type="checkbox"' in html and "Use HTTPS" in html and "Save" in html and "Test Connection" in html, "HTTPS checkbox, Save and Test Connection buttons")
ok(not re.search(r"\b10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|\.local\b(?!\w)", html.replace("bi.local", "")), "no personal addresses in the markup")
ok(len(re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", js)) == 0, "app.js never builds HTML from strings (no innerHTML/eval)")
nvr_js = js[js.index("// ---------- NVRs: Blue Iris"):js.index("// ---------- logs ----------")]
ok("el(" in nvr_js and "innerHTML" not in nvr_js, "NVR code builds its DOM with el() (textContent) only")
ok(not re.search(r"""['"]<\w+""", nvr_js), "NVR code contains no HTML string literals")
ok("password" in nvr_js and "biBody" in nvr_js and "localStorage" not in nvr_js and "sessionStorage" not in nvr_js, "the password is only sent in a request body, never stored in the browser")
ok(not re.search(r"console\.\w+\(", nvr_js), "NVR code never writes to the console")
ok("api('/api/nvr/blueiris/test'" in nvr_js and "api('/api/nvr/blueiris/config'" in nvr_js and "api('/api/nvr/configs'" in nvr_js, "UI is wired to the new endpoints")
ok(all("/api/unifi/" + e in js for e in ("save", "check", "reset-pin", "adopt-all")), "UI still calls the UniFi endpoints (save, check, reset-pin, adopt-all)")
mark = css.index("NVRs: Blue Iris + generic ONVIF/RTSP")
block = css[mark:]
root_vars = set(re.findall(r"(--[\w-]+):", css[:css.index("* { box-sizing")]))
used = set(re.findall(r"var\((--[\w-]+)\)", block))
ok(used <= root_vars, f"new CSS only uses theme variables that exist ({sorted(used - root_vars)})")
ok(not re.search(r"#[0-9a-fA-F]{3,8}\b", block) and "rgb" not in block, "new CSS has no hard-coded colours, so Dark and Light both follow the theme")
ok(css.count("{") == css.count("}"), "CSS braces balance")
node = subprocess.run(["which", "node"], capture_output=True, text=True).stdout.strip()
if node:
    ok(subprocess.run([node, "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True).returncode == 0, "app.js passes node --check")

ctl.close(); httpd.shutdown()
for b in (bi, bi_bad, bi_html, bi_500, bi_redirect, bi_slow, bi_noadmin, bi_leak, bi_big, bi_tls, bi_api):
    try: b.stop()
    except Exception: pass
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
