#!/usr/bin/env python3
"""One-click "Adopt in Protect": unifi.adopt_camera / adopt_many against a simulated Protect console, the
/api/cameras/<id>/adopt-unifi and /api/unifi/adopt-all endpoints, and the web UI wiring. No network needed."""
import io, json, os, sys, tempfile, threading, time, types, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp = tempfile.mkdtemp(prefix="b2o-adopt-test-")
os.environ["HOME"] = tmp
sys.path[:0] = [ROOT]
import app_core, onvif_credentials, ui_server, unifi  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

ADOPT = "/proxy/protect/api/third-party-cameras/adopt"
BOOT = "/proxy/protect/api/bootstrap"


class Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default
    def get_all(self, key):
        value = self.get(key)
        return [value] if value else []


class Response:
    def __init__(self, status, payload, headers=None):
        self.status, self.headers = status, Headers(headers or {})
        self._body = json.dumps(payload).encode()
    def read(self, n=-1): return self._body
    def getcode(self): return self.status
    def __enter__(self): return self
    def __exit__(self, *a): return False


class FakeConsole:
    """Stands in for unifi._opener(base): a UniFi OS console with Protect."""
    def __init__(self, adopt_status=200, adopt_body=None, bootstrap=None, fail_bootstrap=False):
        self.requests, self.adopt_status, self.adopt_body = [], adopt_status, adopt_body or {}
        self.bootstrap = bootstrap if bootstrap is not None else {"cameras": [{"name": "Old", "host": "192.168.1.100"}]}
        self.fail_bootstrap = fail_bootstrap
    def open(self, request, timeout=None):
        path = urllib.parse.urlsplit(request.full_url).path
        headers = {k.lower(): v for k, v in request.header_items()}
        body = json.loads(request.data.decode()) if request.data else None
        self.requests.append((request.get_method(), path, headers, body))
        def fail(code, payload):
            raise urllib.error.HTTPError(request.full_url, code, "x", Headers(), io.BytesIO(json.dumps(payload).encode()))
        if path == "/api/auth/login":
            if body.get("username") != "admin" or body.get("password") != "uipass":
                fail(401, {"message": "bad login for " + str(body.get("password"))})
            return Response(200, {}, {"X-CSRF-Token": "csrf123", "Set-Cookie": "TOKEN=jwt123; path=/; httponly"})
        if headers.get("cookie") != "TOKEN=jwt123":
            fail(401, {"message": "no session"})
        if path == BOOT:
            if self.fail_bootstrap:
                fail(500, {})
            return Response(200, self.bootstrap)
        if path == ADOPT:
            if headers.get("x-csrf-token") != "csrf123":
                fail(403, {"message": "CSRF token missing"})
            if self.adopt_status in (200, 201, 204):
                return Response(self.adopt_status, self.adopt_body)
            fail(self.adopt_status, self.adopt_body)
        fail(404, {})
    def count(self, path): return sum(1 for r in self.requests if r[1] == path)
    def adopts(self): return [r for r in self.requests if r[1] == ADOPT]


def use(console):
    unifi._opener = lambda base: console
    return console


print("== unifi.adopt_camera")
c = use(FakeConsole())
r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.101:8101", "onvifuser", "onvifpass", "AirNav")
ok(r["ok"] and not r["already_adopted"] and "Adopted AirNav" in r["message"], f"adopts a new camera {r}")
(method, path, hdr, body), = c.adopts()
ok(body == {"host": "192.168.1.101:8101", "username": "onvifuser", "password": "onvifpass"}, "exact adopt payload (host includes the port)")
ok(hdr.get("x-csrf-token") == "csrf123" and hdr.get("cookie") == "TOKEN=jwt123", "login cookie and X-CSRF-Token are forwarded on the POST")
ok(hdr.get("content-type") == "application/json" and method == "POST", "JSON POST")
ok(c.count("/api/auth/login") == 1 and c.count(BOOT) == 1, "one login and one bootstrap read")

c = use(FakeConsole())
r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.100:8100", "u", "p", "Carrot")
ok(r["ok"] and r["already_adopted"] and not c.adopts(), "already adopted (found in bootstrap): friendly result, no POST")
c = use(FakeConsole(bootstrap={"cameras": [{"name": "Other", "host": "192.168.1.101:8100"}]}))
r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.101:8101", "u", "p", "AirNav")
ok(r["ok"] and not r["already_adopted"] and len(c.adopts()) == 1, "same IP but a different ONVIF port is a different camera")
c = use(FakeConsole(bootstrap={"cameras": [{"name": "Other", "host": "192.168.1.101:8100"}]}))
ok(unifi._already_in({"192.168.1.101", "192.168.1.101:8100"}, "192.168.1.101:8100") and not unifi._already_in({"192.168.1.101", "192.168.1.101:8100"}, "192.168.1.101:8101"),
   "_already_in matches ip:port exactly")
ok(unifi._already_in({"192.168.1.7"}, "192.168.1.7:8100") and not unifi._already_in({"192.168.1.7"}, "192.168.1.7:8100", shared=True),
   "a bare address only counts for cameras on their own IP")

c = use(FakeConsole(fail_bootstrap=True))
r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.101:8101", "u", "p", "AirNav")
ok(r["ok"] and len(c.adopts()) == 1, "an unreadable camera list does not block adopting")

print("== unifi: missing / bad logins")
for user, pw in (("", ""), ("admin", ""), ("", "uipass")):
    c = use(FakeConsole())
    r = unifi.adopt_camera("192.168.1.2", user, pw, "192.168.1.101:8101", "u", "p")
    ok(not r["ok"] and r["message"] == unifi.NEEDS_LOCAL_LOGIN and r.get("needs_login") and not c.requests, f"API-key-only / missing login ({user!r},{pw!r}) -> clear message, nothing sent")
ok("API keys are read-only" in unifi.NEEDS_LOCAL_LOGIN, "message explains API keys cannot adopt")
c = use(FakeConsole())
r = unifi.adopt_camera("192.168.1.2", "admin", "wrongpass", "192.168.1.101:8101", "u", "p")
ok(not r["ok"] and "sign in" in r["message"].lower() and "wrongpass" not in r["message"] and not c.adopts(), "bad UniFi login is explained and the password is redacted")
r = unifi.adopt_camera("", "admin", "uipass", "192.168.1.101:8101", "u", "p")
ok(not r["ok"] and "console address" in r["message"], "missing console address")
r = unifi.adopt_camera("http://192.168.1.2", "admin", "uipass", "192.168.1.101:8101", "u", "p")
ok(not r["ok"] and "https" in r["message"], "non-https console address rejected")
c = use(FakeConsole())
r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.101", "u", "p", "NoPort")
ok(not r["ok"] and "port" in r["message"] and not c.adopts(), "camera host without :port is refused before any POST")

print("== unifi: adopt errors are readable and never leak the camera password")
for status, needle in ((400, "could not talk"), (403, "refused"), (404, "no direct adopt"), (409, "already adopted"), (500, "internal error"), (502, "internal error")):
    c = use(FakeConsole(adopt_status=status, adopt_body={"message": "camera rejected secretCAMpw"}))
    r = unifi.adopt_camera("192.168.1.2", "admin", "uipass", "192.168.1.101:8101", "onvifuser", "secretCAMpw", "AirNav")
    ok(not r["ok"] and needle in r["message"] and "secretCAMpw" not in r["message"], f"HTTP {status}: {r['message'][:70]!r}")
ok("ONVIF user name and password" in unifi.adopt_camera.__globals__["_adopt_failure"](403, "X", "1.2.3.4:5", "") and
   "local admin" in unifi._adopt_failure(403, "X", "1.2.3.4:5", ""), "403 says whether ONVIF credentials or the UniFi role is the problem")
ok("Could not reach" in unifi._adopt_failure(0, "X", "1.2.3.4:5", "timed out"), "no answer at all is reported")

print("== unifi: _post_json / _login")
c = use(FakeConsole())
session = {"cookie": "TOKEN=jwt123", "csrf": "csrf123"}
status, data, err = unifi._post_json("https://192.168.1.2" + ADOPT, {"a": 1}, c, session)
ok(status == 200 and data == {} and err == "", "_post_json success")
status, data, err = unifi._post_json("https://192.168.1.2" + ADOPT, {"a": 1}, c, {"cookie": "TOKEN=jwt123", "csrf": "nope"}, secrets=("zzz",))
ok(status == 403 and "403" in err, "_post_json reports the HTTP status")
status, data, err = unifi._post_json("https://192.168.1.2/x", {}, types.SimpleNamespace(open=lambda *a, **k: (_ for _ in ()).throw(OSError("boom pw1"))), session, secrets=("pw1",))
ok(status == 0 and "pw1" not in err, "_post_json: connection failure has status 0 and no secrets")
s, e = unifi._login("https://192.168.1.2", "admin", "uipass", c)
ok(s == {"cookie": "TOKEN=jwt123", "csrf": "csrf123"}, "_login keeps the session cookie and the CSRF header")
class UpdatedCsrf(FakeConsole):
    def open(self, request, timeout=None):
        if request.full_url.endswith("/api/auth/login"):
            return Response(200, {}, {"X-Updated-CSRF-Token": "upd9", "Set-Cookie": "TOKEN=jwt123"})
        return super().open(request, timeout)
s, e = unifi._login("https://192.168.1.2", "admin", "uipass", UpdatedCsrf())
ok(s and s["csrf"] == "upd9", "_login also accepts X-Updated-CSRF-Token")

print("== unifi: _adopted_hosts")
ok(unifi._adopted_hosts(None) == set() and unifi._adopted_hosts({}) == set() and unifi._adopted_hosts({"cameras": "x"}) == set()
   and unifi._adopted_hosts({"cameras": [1, None, "x", {"host": 5}]}) == set(), "garbage bootstrap data is ignored")
ok(unifi._adopted_hosts({"cameras": [{"host": "192.168.1.9:8100"}, {"connectionHost": "192.168.1.8"}]}) == {"192.168.1.9", "192.168.1.9:8100", "192.168.1.8"}, "hosts and host:port are collected")

print("== unifi.adopt_many")
targets = [{"name": "Carrot", "host": "192.168.1.100:8100", "username": "u", "password": "p"},
           {"name": "AirNav", "host": "192.168.1.101:8101", "username": "u", "password": "p"},
           {"name": "Scanner", "host": "192.168.1.102:8102", "username": "u", "password": "p"}]
c = use(FakeConsole())
r = unifi.adopt_many("192.168.1.2", "admin", "uipass", targets)
ok(r["ok"] and (r["adopted"], r["already_adopted"], r["failed"]) == (2, 1, 0) and len(r["results"]) == 3, f"batch result {r['message']}")
ok(c.count("/api/auth/login") == 1 and c.count(BOOT) == 1 and len(c.adopts()) == 2, "ONE login, ONE bootstrap read, two adopts")
ok([a[3]["host"] for a in c.adopts()] == ["192.168.1.101:8101", "192.168.1.102:8102"], "only the not-yet-adopted cameras are posted")
ok(r["message"].startswith("Adopted 2, already in Protect 1, failed 0."), "concise human-readable summary")
c = use(FakeConsole(adopt_status=403, adopt_body={"message": "bad p"}))
r = unifi.adopt_many("192.168.1.2", "admin", "uipass", targets)
ok(not r["ok"] and r["failed"] == 2 and r["already_adopted"] == 1 and "failed 2" in r["message"] and "bad p" not in r["message"], "failures are counted and redacted")
r = unifi.adopt_many("192.168.1.2", "", "", targets)
ok(not r["ok"] and r["message"] == unifi.NEEDS_LOCAL_LOGIN and r["results"] == [], "batch without a local login explains why")
r = unifi.adopt_many("192.168.1.2", "admin", "uipass", [])
ok(not r["ok"] and r["results"] == [], "nothing to adopt is not ok")

print("== ui_server endpoints")
def body(cid, name, state="stopped", ip="", port=0, owns=True):
    return ({"id": cid, "name": name, "url": "https://x.example", "source_type": "webpage"},
            types.SimpleNamespace(state=state, advertised_ip=ip, onvif_port=port, owns_alias=owns, detail="", device_xaddr="", rtsp_url="",
                                  frames=0, latest_jpeg=b"", rtsp_port=0))
ID_RUN, ID_RUN2, ID_STOP = "aaaaaaaa-0000-0000-0000-000000000001", "aaaaaaaa-0000-0000-0000-000000000002", "aaaaaaaa-0000-0000-0000-000000000003"
os.makedirs(os.path.dirname(app_core.config_path()), exist_ok=True)
json.dump({"cameras": [], "start_on_open": False, "open_at_login": False}, open(app_core.config_path(), "w"))
ctl = ui_server.Controller()
rows = [body(ID_RUN, "AirNav", "running", "192.168.1.101", 8101), body(ID_RUN2, "Scanner", "running", "192.168.1.102", 8102), body(ID_STOP, "Idle")]
ctl.config["cameras"] = [r[0] for r in rows]
ctl.runtimes = {r[0]["id"]: r[1] for r in rows}
secrets = {unifi.PASSWORD_ACCOUNT: "uipass"}
unifi.load_secret = lambda account: secrets.get(account, "")
unifi.save_secret = lambda account, secret: (secrets.__setitem__(account, secret) or (True, ""))
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
def req(method, path, payload=None, token="tok"):
    r = urllib.request.Request(base_url + path, method=method, data=None if payload is None else json.dumps(payload).encode())
    if token: r.add_header("X-Auth-Token", token)
    if payload is not None: r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp: return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"null")

ctl.config.update({"unifi_host": "192.168.1.2", "unifi_username": "admin", "unifi_password_saved": True})
c = use(FakeConsole())
s, b = req("POST", f"/api/cameras/{ID_RUN}/adopt-unifi")
ok(s == 200 and b["ok"] and not b["already_adopted"] and b["host"] == "192.168.1.101:8101" and "Adopted AirNav" in b["message"], f"running camera is adopted {b}")
ok(c.adopts()[0][3] == {"host": "192.168.1.101:8101", "username": "admin", "password": "admin"}, "payload uses the live ip:onvif_port and the ONVIF login (admin / admin by default)")
ok("admin" not in json.dumps(b).replace("Adopted AirNav in UniFi Protect.", "") and "uipass" not in json.dumps(b), "response never contains a password")
ok(any("Adopt in Protect, AirNav" in line for line in ctl.logs) and not any("uipass" in line or "'admin'" in line for line in ctl.logs), "outcome is logged without passwords")
s, b = req("POST", f"/api/cameras/{ID_STOP}/adopt-unifi")
ok(s == 400 and b["error"] == "Start the camera first so it has a live IP and ONVIF port.", "a stopped camera is refused with a clear 400")
s, b = req("POST", "/api/cameras/bbbbbbbb-0000-0000-0000-000000000009/adopt-unifi")
ok(s == 404, "unknown camera -> 404")
s, b = req("POST", f"/api/cameras/{ID_RUN}/adopt-unifi", token="wrong")
ok(s in (401, 403), "requires the UI token")
s, b = req("GET", f"/api/cameras/{ID_RUN}/adopt-unifi")
ok(s in (404, 405), "GET does nothing")
c = use(FakeConsole(bootstrap={"cameras": [{"host": "192.168.1.101:8101"}]}))
s, b = req("POST", f"/api/cameras/{ID_RUN}/adopt-unifi")
ok(s == 200 and b["ok"] and b["already_adopted"], "already in Protect is reported as such")
secrets[unifi.PASSWORD_ACCOUNT] = ""
s, b = req("POST", f"/api/cameras/{ID_RUN}/adopt-unifi")
ok(s == 200 and not b["ok"] and b["needs_login"] and "Local UniFi username and password" in b["message"], "no saved UniFi password -> guided to UniFi settings")
secrets[unifi.PASSWORD_ACCOUNT] = "uipass"

c = use(FakeConsole())
s, b = req("POST", "/api/unifi/adopt-all")
ok(s == 200 and b["ok"] and b["adopted"] == 2 and b["failed"] == 0 and len(b["results"]) == 2, f"adopt-all adopts every running camera {b.get('message')}")
ok(c.count("/api/auth/login") == 1 and c.count(BOOT) == 1, "adopt-all signs in once and reads Protect once")
ok(sorted(a[3]["host"] for a in c.adopts()) == ["192.168.1.101:8101", "192.168.1.102:8102"] and all(a[3]["username"] == "admin" for a in c.adopts()), "stopped cameras are skipped; live ip:port for each")
ok(any("Adopt running cameras" in line for line in ctl.logs) and "password" not in json.dumps(b).lower().replace("passwords", ""), "summary logged; no passwords returned")
ok(ctl.state()["unifi"]["last_check"]["message"] == b["message"], "result also shows in the UniFi status")
s, b = req("POST", "/api/unifi/adopt-all", token="wrong")
ok(s in (401, 403), "adopt-all requires the UI token")
for runtime in ctl.runtimes.values(): runtime.state = "stopped"
s, b = req("POST", "/api/unifi/adopt-all")
ok(s == 400 and b["error"] == "Start at least one camera first.", "adopt-all with nothing running -> 400")
for runtime in list(ctl.runtimes.values())[:2]: runtime.state = "running"
onvif_credentials.effective = lambda config, loader=None: ("viewer", None, True)
s, b = req("POST", "/api/unifi/adopt-all")
ok(s == 409 and "ONVIF password" in b["error"], "an unreadable saved ONVIF password is a clear error, not a blank adopt")

print("== web UI wiring")
js = open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()
html = open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8").read()
css = open(os.path.join(ROOT, "ui", "styles.css"), encoding="utf-8").read()
ok("/adopt-unifi" in js and "Adopt in Protect" in js and "adopt-btn" in js and "Adopting" in js, "camera card has the Adopt in Protect button")
ok("Already in UniFi Protect" in js and "Adopted in UniFi Protect" in js and "needs_login" in js and "setNvrTab('unifi')" in js, "toasts, and a jump to UniFi settings when no login is saved")
ok("$('.adopt-btn', card).hidden = cam.state !== 'running'" in js, "button only shows while the camera runs")
ok('id="unifiAdoptAll"' in html and "Adopt Running Cameras" in html and html.index('id="unifiCheck"') < html.index('id="unifiAdoptAll"'), "UniFi panel has Adopt Running Cameras next to Test Connection")
ok("Uses your local UniFi admin login to add running cameras directly by IP:port" in html, "helper note")
ok("/api/unifi/adopt-all" in js and "adoptAllUnifi" in js and "adopt-results" in js and ".adopt-results" in css, "adopt-all results are listed in the UniFi status area")
wf = open(os.path.join(ROOT, ".github", "workflows", "build-release.yml"), encoding="utf-8").read()
ok("tests/test_unifi_adopt.py" in wf, "CI runs this suite")

httpd.shutdown()
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
