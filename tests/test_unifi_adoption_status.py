#!/usr/bin/env python3
"""Live UniFi Protect adoption state for each camera card: unifi.match_adoption / get_adoption_status against a
simulated Protect console, GET /api/unifi/adoption-status (30 s cache, ?refresh=1, dropped after an adopt) and the UI wiring."""
import io, json, os, sys, tempfile, threading, time, types, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp = tempfile.mkdtemp(prefix="b2o-adoptstate-test-")
os.environ["HOME"] = tmp
sys.path[:0] = [ROOT]
import app_core, onvif_credentials, ui_server, unifi  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

ADOPT = "/proxy/protect/api/third-party-cameras/adopt"
BOOT = "/proxy/protect/api/bootstrap"
CAMERAS_PATH = "/proxy/protect/api/cameras"
BOOTSTRAP_PATH = "/proxy/protect/api/bootstrap"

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
    def __init__(self, cameras=None, bootstrap=None, fail_login=False, fail_cameras=False, fail_bootstrap=False):
        self.requests, self.cameras, self.bootstrap = [], cameras or [], bootstrap or {}
        self.fail_login, self.fail_cameras, self.fail_bootstrap = fail_login, fail_cameras, fail_bootstrap
    def open(self, request, timeout=None):
        path = urllib.parse.urlsplit(request.full_url).path
        headers = {k.lower(): v for k, v in request.header_items()}
        body = json.loads(request.data.decode()) if request.data else None
        self.requests.append((request.get_method(), path, headers, body))
        def fail(code, payload):
            raise urllib.error.HTTPError(request.full_url, code, "x", Headers(), io.BytesIO(json.dumps(payload).encode()))
        if path == "/api/auth/login":
            if self.fail_login:
                fail(401, {"message": "login failed"})
            if body.get("username") != "admin" or body.get("password") != "uipass":
                fail(401, {"message": "bad login for " + str(body.get("password"))})
            return Response(200, {}, {"X-CSRF-Token": "csrf123", "Set-Cookie": "TOKEN=jwt123; path=/; httponly"})
        if headers.get("cookie") != "TOKEN=jwt123":
            fail(401, {"message": "no session"})
        if path == CAMERAS_PATH:
            if self.fail_cameras:
                fail(500, {})
            return Response(200, self.cameras)
        if path == BOOTSTRAP_PATH:
            if self.fail_bootstrap:
                fail(500, {})
            return Response(200, self.bootstrap)
        if path == ADOPT:
            return Response(200, {})
        fail(404, {})
    def count(self, path): return sum(1 for r in self.requests if r[1] == path)
    def adopts(self): return [r for r in self.requests if r[1] == ADOPT]


def use(console):
    unifi._opener = lambda base: console
    return console



def row(ip, port, adopted=True, state="CONNECTED", name="Cam", **extra):
    r = {"id": "p-" + ip + "-" + str(port), "name": name, "host": ip, "isAdopted": adopted, "isAdopting": False,
         "isAdoptedByOther": False, "isThirdPartyCamera": True, "state": state}
    if port is not None:
        r["thirdPartyCameraInfo"] = {"port": str(port)}
    r.update(extra)
    return r

def T(cid, host, shared=False): return {"id": cid, "host": host, "shared_ip": shared}

print("== unifi._protect_port / _row_state")
ok(unifi._protect_port(row("192.168.1.102", 8102)) == "8102", "port from thirdPartyCameraInfo.port")
ok(unifi._protect_port({"host": "192.168.1.9:8100"}) == "8100" and unifi._protect_port({"host": "192.168.1.9"}) == "", "port from host:port, or none")
ok(unifi._row_state(row("1.1.1.1", 1)) == "adopted", "isAdopted + CONNECTED -> adopted")
ok(unifi._row_state(row("1.1.1.1", 1, state="DISCONNECTED")) == "adopted_offline", "isAdopted + DISCONNECTED -> adopted_offline")
ok(unifi._row_state({"isAdopted": True, "isConnected": False}) == "adopted_offline", "isConnected false -> adopted_offline")
ok(unifi._row_state({"isAdopted": True}) == "adopted", "adopted with no connection info counts as adopted")
ok(unifi._row_state(row("1.1.1.1", 1, adopted=False)) == "pending", "discovered, isAdopted false -> pending")
ok(unifi._row_state(row("1.1.1.1", 1, adopted=False, isAdopting=True)) == "pending", "isAdopting -> pending")
ok(unifi._row_state(row("1.1.1.1", 1, isAdoptedByOther=True)) == "pending", "adopted by another console is not ours")

print("== unifi.match_adoption")
rows_ = [row("192.168.1.100", 8100, name="Carrot"), row("192.168.1.101", 8101, state="DISCONNECTED", name="AirNav"),
         row("192.168.1.102", 8102, adopted=False), 7, None, "x", {"host": 5}]
m = unifi.match_adoption(rows_, [T("a", "192.168.1.100:8100"), T("b", "192.168.1.101:8101"), T("c", "192.168.1.102:8102"), T("d", "192.168.1.103:8103")])
ok(m["a"] == {"state": "adopted", "protect_name": "Carrot", "protect_id": "p-192.168.1.100-8100"}, f"adopted + name/id {m['a']}")
ok(m["b"]["state"] == "adopted_offline" and m["c"]["state"] == "pending" and m["d"]["state"] == "not_adopted", "offline / pending / not_adopted; garbage rows ignored")
ok(unifi.match_adoption([row("192.168.1.101", 8100)], [T("a", "192.168.1.101:8101")])["a"]["state"] == "not_adopted", "same IP but a different ONVIF port does not match")
ok(unifi.match_adoption([row("192.168.1.7", None)], [T("a", "192.168.1.7:8100")])["a"]["state"] == "adopted", "a port-less row matches a camera on its own IP")
ok(unifi.match_adoption([row("192.168.1.7", None)], [T("a", "192.168.1.7:8100", shared=True)])["a"]["state"] == "not_adopted", "...but not a camera on a shared IP")
m = unifi.match_adoption([row("192.168.1.7", None)], [T("a", "192.168.1.7:8100"), T("b", "192.168.1.7:8101")])
ok(m["a"]["state"] == m["b"]["state"] == "not_adopted", "...nor when two of our cameras use that IP")
ok(unifi.match_adoption([row("192.168.1.9", 8100, adopted=False), row("192.168.1.9", 8100)], [T("a", "192.168.1.9:8100")])["a"]["state"] == "adopted", "an adopted row beats a stale discovered duplicate")
ok(unifi.match_adoption([{"connectionHost": "192.168.1.4:8100", "isAdopted": True}], [T("a", "192.168.1.4:8100")])["a"]["state"] == "adopted", "connectionHost with port also matches")
ok(unifi.match_adoption(None, [T("a", "1.2.3.4:5")])["a"]["state"] == "not_adopted" and unifi.match_adoption([], []) == {}, "empty inputs")

print("== unifi._adopted_hosts ignores discovered-only rows")
ok(unifi._adopted_hosts({"cameras": [row("192.168.1.102", 8102, adopted=False)]}) == set(), "an un-adopted discovered row is not 'already in Protect'")
ok("192.168.1.102:8102" in unifi._adopted_hosts({"cameras": [row("192.168.1.102", 8102)]}), "thirdPartyCameraInfo.port gives ip:port for the pre-check")

print("== unifi.get_adoption_status")
targets = [T("a", "192.168.1.101:8101"), T("b", "192.168.1.102:8102")]
c = use(FakeConsole(cameras=[row("192.168.1.101", 8101, name="AirNav"), row("192.168.1.102", 8102, state="DISCONNECTED")]))
s = unifi.get_adoption_status("192.168.1.2", "admin", "uipass", targets)
ok(s["ok"] and s["cameras"]["a"]["state"] == "adopted" and s["cameras"]["b"]["state"] == "adopted_offline", "reads /proxy/protect/api/cameras")
ok(s["adopted"] == 2 and s["total"] == 2 and c.count(CAMERAS_PATH) == 1 and c.count(BOOT) == 0 and not c.adopts(), "counts in-Protect cameras; read-only, no bootstrap needed")
ok(all(r[0] == "GET" for r in c.requests if r[1] != "/api/auth/login"), "only GETs after sign-in")
c = use(FakeConsole(fail_cameras=True, bootstrap={"cameras": [row("192.168.1.101", 8101)]}))
s = unifi.get_adoption_status("192.168.1.2", "admin", "uipass", targets)
ok(s["ok"] and s["cameras"]["a"]["state"] == "adopted" and s["cameras"]["b"]["state"] == "not_adopted" and c.count(BOOT) == 1, "falls back to bootstrap when the cameras list fails")
c = use(FakeConsole(fail_cameras=True, fail_bootstrap=True))
s = unifi.get_adoption_status("192.168.1.2", "admin", "uipass", targets)
ok(not s["ok"] and {v["state"] for v in s["cameras"].values()} == {"unknown"} and "camera list" in s["reason"], "both lists failing -> unknown with a reason")
for user, pw in (("", ""), ("admin", "")):
    c = use(FakeConsole())
    s = unifi.get_adoption_status("192.168.1.2", user, pw, targets)
    ok(not s["ok"] and s["cameras"]["a"]["state"] == "unknown" and "username and password" in s["cameras"]["a"]["reason"] and not c.requests, f"no local login ({user!r}) -> unknown, nothing sent")
c = use(FakeConsole())
s = unifi.get_adoption_status("192.168.1.2", "admin", "wrongpass", targets)
ok(not s["ok"] and "sign in" in s["reason"].lower() and "wrongpass" not in json.dumps(s), "bad login -> unknown, password redacted")
s = unifi.get_adoption_status("", "admin", "uipass", targets)
ok(not s["ok"] and s["cameras"]["b"]["state"] == "unknown", "no console address -> unknown")
s = unifi.get_adoption_status("http://192.168.1.2", "admin", "uipass", targets)
ok(not s["ok"] and "https" in s["reason"], "non-https console rejected")

print("== GET /api/unifi/adoption-status")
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
onvif_credentials.effective = lambda config, loader=None: ("admin", "admin", True)
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
def req(method, path, payload=None, token="tok"):
    r = urllib.request.Request(base_url + path, method=method, data=None if payload is None else json.dumps(payload).encode())
    if token: r.add_header("X-Auth-Token", token)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp: return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"null")

s, b = req("GET", "/api/unifi/adoption-status")
ok(s == 200 and not b["configured"] and b["cameras"][ID_RUN]["state"] == "unknown" and "No UniFi console" in b["reason"], "no NVR configured -> unknown + reason")
ctl.config.update({"unifi_host": "192.168.1.2", "unifi_username": "admin", "unifi_password_saved": True})
c = use(FakeConsole(cameras=[row("192.168.1.101", 8101, name="AirNav"), row("192.168.1.102", 8102, adopted=False)]))
s, b = req("GET", "/api/unifi/adoption-status")
ok(s == 200 and b["ok"] and b["configured"] and b["cameras"][ID_RUN]["state"] == "adopted" and b["cameras"][ID_RUN2]["state"] == "pending", f"running cameras matched {b.get('cameras')}")
ok(ID_STOP not in b["cameras"] and b["adopted"] == 1 and b["total"] == 2, "stopped cameras are left out; 1 of 2 in Protect")
s, b = req("GET", "/api/unifi/adoption-status")
ok(c.count(CAMERAS_PATH) == 1, "second GET within 30 s is served from the cache")
s, b = req("GET", "/api/unifi/adoption-status?refresh=1")
ok(c.count(CAMERAS_PATH) == 2, "?refresh=1 asks Protect again")
s, b = req("GET", "/api/unifi/adoption-status", token="")
ok(s in (401, 403), "needs the API token")
s, b = req("POST", f"/api/cameras/{ID_RUN2}/adopt-unifi")
ok(s == 200 and b["ok"] and ctl._adoption_cache is None, "adopting drops the cached status")
c.cameras = [row("192.168.1.101", 8101), row("192.168.1.102", 8102)]
s, b = req("GET", "/api/unifi/adoption-status")
ok(b["cameras"][ID_RUN2]["state"] == "adopted" and b["adopted"] == 2, "next GET shows the newly adopted camera")
ctl._forget_adoption_status(); unifi_get = unifi.get_adoption_status
unifi.get_adoption_status = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
s, b = req("GET", "/api/unifi/adoption-status")
ok(s == 200 and not b["ok"] and b["cameras"][ID_RUN]["state"] == "unknown", "an unexpected error is 'unknown', never a 500")
unifi.get_adoption_status = unifi_get
rows[1][1].state = "stopped"
s, b = req("GET", "/api/unifi/adoption-status")
ok(ID_RUN2 not in b["cameras"] and b["total"] == 1, "the cache key follows which cameras are running")

print("== web UI wiring")
js = open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()
css = open(os.path.join(ROOT, "ui", "styles.css"), encoding="utf-8").read()
ok("/api/unifi/adoption-status" in js and "loadAdoption(true)" in js and "setInterval(() => loadAdoption(), 30000)" in js, "UI polls status and refreshes after adopting")
ok(all(t in js for t in ("\\u2713 In Protect", "In Protect \\u00B7 Offline", "Needs Adoption", "Adopt Running Cameras (")), "state labels and N of M on Adopt Running Cameras")
ok("applyAdoptButton($('.adopt-btn', card), cam)" in js and "Adopt it again?" in js, "cards apply the state; re-adopting an adopted camera asks first")
ok(all(t in css for t in (".adopt-btn.adopt-in", ".adopt-btn.adopt-offline", ".adopt-btn.adopt-needed", ".adopt-btn.adopt-unknown", "@keyframes adopt-pulse")), "state styles")
ok("prefers-reduced-motion: reduce) { .adopt-btn.adopt-needed { animation: none; }" in css, "pulse respects reduced motion")
ok("protect-badge" in js and "applyProtectBadge($('.protect-badge', card), cam)" in js and "el('span', '', 'Protect')" in js and "createElementNS" in js, "cards show a Protect pill next to the name")
ok(".protect-badge {" in css and ".protect-badge.offline" in css and ".protect-badge[hidden] { display: none; }" in css, "Protect pill styles: UniFi blue, amber offline, hidden otherwise")
ok("badge.hidden = !inProtect" in js and "info.state === 'adopted' || info.state === 'adopted_offline'" in js, "pill only for adopted / adopted_offline")
wf = open(os.path.join(ROOT, ".github", "workflows", "build-release.yml"), encoding="utf-8").read()
ok("tests/test_unifi_adoption_status.py" in wf, "CI runs this suite")

httpd.shutdown()
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
