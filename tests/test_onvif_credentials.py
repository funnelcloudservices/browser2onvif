#!/usr/bin/env python3
"""ONVIF credentials tests (Linux, no Mac needed): defaults, Keychain, WS-Security / Basic checks,
require-auth policy over real HTTP, the settings API, NVR presets and cameras.json safety."""
import base64, copy, hashlib, http.client, json, os, re, socket, subprocess, sys, tempfile, threading, urllib.error, urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-onvifcred-")
os.environ["HOME"] = TMP
sys.path[:0] = [ROOT]

import app_core, camera, netutil, onvif_server, onvif_credentials as oc, ui_server, unifi, nvr_integrations as nvr  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


# ---- fake macOS Keychain behind unifi.subprocess.run -------------------------------------------
store, calls = {}, []


def fake_run(args, **kw):
    calls.append((list(args), kw.get("input")))
    if args[:2] == [unifi.SECURITY, "-i"]:
        m = re.search(r"-a (\S+) -X ([0-9a-f]+)", kw.get("input") or "")
        store[m.group(1)] = bytes.fromhex(m.group(2)).decode()
        return subprocess.CompletedProcess(args, 0, "", "")
    if "find-generic-password" in args:
        acct = args[args.index("-a") + 1]
        return subprocess.CompletedProcess(args, 0 if acct in store else 44, store.get(acct, "") + "\n", "")
    if "delete-generic-password" in args:
        store.pop(args[args.index("-a") + 1], None)
        return subprocess.CompletedProcess(args, 0, "", "")
    return subprocess.CompletedProcess(args, 1, "", "")


real_run = subprocess.run   # unifi.subprocess IS the subprocess module, so keep the real one for node
unifi.subprocess.run = fake_run


def fresh_credentials(user="admin", password="admin", require=False):
    oc.CURRENT.set(user, password, require)


# ---- SOAP helpers ---------------------------------------------------------------------------------
def soap(action, header=""):
    return (
        '<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl">'
        f"<s:Header>{header}</s:Header><s:Body><{action} xmlns=\"http://www.onvif.org/ver10/device/wsdl\"/></s:Body></s:Envelope>"
    ).encode()


def wsse_text(user, password, ptype="PasswordText"):
    return (
        '<Security xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"><UsernameToken>'
        f'<Username>{user}</Username><Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#{ptype}">{password}</Password>'
        "</UsernameToken></Security>"
    )


def wsse_digest(user, password, nonce=b"0123456789abcdef", created="2026-12-12T18:00:00Z"):
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return (
        '<wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
        'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"><wsse:UsernameToken>'
        f'<wsse:Username>{user}</wsse:Username>'
        f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</wsse:Password>'
        f'<wsse:Nonce>{base64.b64encode(nonce).decode()}</wsse:Nonce><wsu:Created>{created}</wsu:Created>'
        "</wsse:UsernameToken></wsse:Security>"
    )


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


# ================================================================ defaults + settings view
section("defaults")
ok((oc.DEFAULT_USERNAME, oc.DEFAULT_PASSWORD) == ("admin", "admin"), "default credentials are admin / admin")
view = oc.settings_from_config({"cameras": []})
ok(view == {"username": "admin", "using_default_password": True, "has_custom_password": False, "require_auth": False},
   "empty settings -> admin, default password, require_auth False")
ok(oc.effective({"cameras": []}) == ("admin", "admin", False), "effective credentials with nothing saved are admin / admin / not required")
ok("password" not in view and set(view) == {"username", "using_default_password", "has_custom_password", "require_auth"}, "settings view never has a password field")
view = oc.settings_from_config({"onvif_username": "viewer", "onvif_password_saved": True, "onvif_require_auth": True})
ok(view["username"] == "viewer" and view["has_custom_password"] and not view["using_default_password"] and view["require_auth"], "custom settings view")
ok(oc.apply_to_live({"cameras": []}) is True and oc.CURRENT.snapshot() == ("admin", "admin", False), "apply_to_live({}) -> live admin / admin")
ok(oc.apply_to_live({"onvif_password_saved": True}, lambda: "") is False and oc.CURRENT.snapshot()[1] is None, "unreadable saved password -> live password None (fails closed)")
ok(oc.apply_to_live({"onvif_password_saved": True}, lambda: (_ for _ in ()).throw(OSError("no keychain"))) is False, "Keychain error -> fails closed, no crash")
ok(oc.clean_username(" bob ") == "bob", "clean_username trims")
for bad in ("", "   ", "a:b", "x" * 65):
    try:
        oc.clean_username(bad); ok(False, f"clean_username rejects {bad[:8]!r}")
    except ValueError:
        ok(True, f"clean_username rejects {bad[:8]!r}")
try:
    oc.clean_password("a\nb"); ok(False, "clean_password rejects control characters")
except ValueError:
    ok(True, "clean_password rejects control characters")
ok(oc.PRE_AUTH_ACTIONS >= {"GetSystemDateAndTime", "GetCapabilities", "GetServices"}, "pre-auth actions include GetSystemDateAndTime / GetCapabilities / GetServices")

# ================================================================ Keychain
section("keychain")
secret = 'p@ss "w0rd"\\ $(x) é'
ok(oc.save_password(secret) == (True, ""), "custom password saved")
ok(store.get(oc.KEYCHAIN_ACCOUNT) == secret and oc.load_password() == secret, "stored under account onvif_password and read back")
ok(all(secret not in " ".join(c[0]) and secret.encode().hex() not in " ".join(c[0]) for c in calls), "password never on a command line")
ok(any(c[0] == [unifi.SECURITY, "-i"] and secret.encode().hex() in (c[1] or "") for c in calls), "password sent on stdin to security -i")
ok(oc.effective({"onvif_username": "u", "onvif_password_saved": True}) == ("u", secret, False), "effective reads the Keychain only when saved")
ok(oc.save_password("") == (True, "") and oc.KEYCHAIN_ACCOUNT not in store, "empty password deletes the Keychain item")
ok(oc.effective({"onvif_password_saved": False}) == ("admin", "admin", False), "no saved password -> default again")

# ================================================================ verification
section("WS-UsernameToken and Basic")
creds = ("admin", "s3cret", True)
V = lambda h, b: oc.verify(h, b, creds)
ok(V({}, soap("GetProfiles", wsse_text("admin", "s3cret"))) == oc.VALID, "PasswordText valid")
ok(V({}, soap("GetProfiles", wsse_text("admin", "nope"))) == oc.INVALID, "PasswordText wrong password")
ok(V({}, soap("GetProfiles", wsse_text("root", "s3cret"))) == oc.INVALID, "PasswordText wrong user")
ok(V({}, soap("GetProfiles", wsse_text("admin", "s3cret", "PasswordText").replace('Type="', 'Foo="'))) == oc.VALID, "token without a Type is PasswordText")
ok(V({}, soap("GetProfiles", wsse_digest("admin", "s3cret"))) == oc.VALID, "PasswordDigest valid (Base64(SHA1(nonce+created+password)))")
ok(V({}, soap("GetProfiles", wsse_digest("admin", "wrong"))) == oc.INVALID, "PasswordDigest wrong password")
ok(V({}, soap("GetProfiles", wsse_digest("bob", "s3cret"))) == oc.INVALID, "PasswordDigest wrong user")
ok(oc.digest_for(base64.b64encode(b"abc").decode(), "2026", "pw") == base64.b64encode(hashlib.sha1(b"abc2026pw").digest()).decode(), "digest_for matches the spec formula")
bad_nonce = wsse_digest("admin", "s3cret").replace(base64.b64encode(b"0123456789abcdef").decode(), "!!notbase64!!")
ok(V({}, soap("GetProfiles", bad_nonce)) == oc.INVALID, "PasswordDigest with a bad nonce is invalid, no crash")
ok(V({}, soap("GetProfiles", re.sub(r"<wsu:Created>.*?</wsu:Created>", "", wsse_digest("admin", "s3cret")))) == oc.INVALID, "PasswordDigest without Created is invalid")
ok(V({}, soap("GetProfiles")) == oc.ABSENT, "no credentials -> absent")
ok(V({}, b"") == oc.ABSENT and V({}, b"<not xml") == oc.ABSENT, "empty / broken bodies -> absent, no crash")
ok(V(basic("admin", "s3cret"), soap("GetProfiles")) == oc.VALID, "HTTP Basic valid")
ok(V(basic("admin", "bad"), soap("GetProfiles")) == oc.INVALID and V(basic("x", "s3cret"), soap("GetProfiles")) == oc.INVALID, "HTTP Basic wrong password / user")
ok(V({"Authorization": "Basic !!!"}, soap("GetProfiles")) == oc.INVALID, "malformed Basic header is invalid")
ok(V({"Authorization": "Basic " + base64.b64encode(b"nocolon").decode()}, b"") == oc.INVALID, "Basic without a colon is invalid")
ok(V({"Authorization": "Bearer abc"}, b"") == oc.ABSENT, "non-Basic Authorization is ignored")
ok(V(basic("admin", "s3cret"), soap("GetProfiles", wsse_text("admin", "bad"))) == oc.INVALID, "WS-UsernameToken wins over Basic when both are sent")
ok(oc.verify({}, soap("GetProfiles", wsse_text("admin", "x")), ("admin", None, True)) == oc.INVALID, "unreadable (None) password never matches")
ok(oc.verify({}, soap("GetProfiles", wsse_text("admin", "")), ("admin", None, True)) == oc.INVALID, "empty token password does not match an unreadable password")
doctype = b'<!DOCTYPE x [<!ENTITY a "b">]>' + soap("GetProfiles", wsse_text("admin", "s3cret"))
ok(V({}, doctype) == oc.ABSENT, "DOCTYPE bodies are not parsed")
ok(oc.decide("GetSystemDateAndTime", oc.ABSENT, True) == "allow" and oc.decide("GetSystemDateAndTime", oc.INVALID, True) == "allow", "decide: GetSystemDateAndTime always allowed")
ok(oc.decide("GetProfiles", oc.ABSENT, False) == "allow" and oc.decide("GetProfiles", oc.ABSENT, True) == "deny", "decide: unauthenticated allowed only while not required")
ok(oc.decide("GetProfiles", oc.INVALID, False) == "allow-mismatch" and oc.decide("GetProfiles", oc.INVALID, True) == "deny", "decide: wrong login is logged when optional, refused when required")
ok(oc.decide("GetProfiles", oc.VALID, True) == "allow", "decide: valid login allowed")

# ================================================================ live ONVIF server over HTTP
section("ONVIF server (real HTTP)")


class Cam:
    name, serial, mac, prefix, fps = "Weather Radar", "B2O1", "02:00:00:00:00:01", 24, 10
    latest_jpeg = b"\xff\xd8jpeg\xff\xd9"
    advertised_ip = "127.0.0.1"
    onvif_port = 0
    rtsp_url = "rtsp://127.0.0.1:8600/live"
    device_xaddr = "http://127.0.0.1:0/onvif/device_service"
    media_xaddr = "http://127.0.0.1:0/onvif/media_service"


logs = []
httpd = ThreadingHTTPServer(("127.0.0.1", 0), onvif_server.Handler)
httpd.daemon_threads = True
httpd.camera, httpd.log = Cam(), logs.append
threading.Thread(target=httpd.serve_forever, daemon=True).start()
oport = httpd.server_address[1]


def onvif(action, header="", headers=None, path="/onvif/device_service"):
    conn = http.client.HTTPConnection("127.0.0.1", oport, timeout=5)
    h = {"Content-Type": "application/soap+xml"}
    h.update(headers or {})
    conn.request("POST", path, body=soap(action, header), headers=h)
    r = conn.getresponse()
    data = r.read().decode()
    out = (r.status, data, r.getheader("WWW-Authenticate"))
    conn.close()
    return out


def get(path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", oport, timeout=5)
    conn.request("GET", path, headers=headers or {})
    r = conn.getresponse()
    out = (r.status, r.read(), r.getheader("WWW-Authenticate"))
    conn.close()
    return out


# require_auth OFF (upgrade-safe default): everything keeps working
fresh_credentials("admin", "admin", False)
ok(onvif("GetProfiles")[0] == 200, "optional: unauthenticated GetProfiles still works (existing adoptions never drop)")
ok(onvif("GetStreamUri")[0] == 200, "optional: unauthenticated GetStreamUri still works")
ok(onvif("GetProfiles", wsse_text("admin", "admin"))[0] == 200, "optional: correct admin/admin works")
ok(onvif("GetProfiles", wsse_digest("admin", "admin"))[0] == 200, "optional: correct digest works")
n = len(logs)
st, _, _ = onvif("GetProfiles", wsse_text("admin", "wrong"))
ok(st == 200, "optional: a mismatching login is noted but allowed")
ok(any("does not match" in l for l in logs[n:]) and not any("wrong" in l for l in logs), "optional: mismatch is logged without the password")
ok(get("/snapshot.jpg")[0] == 200, "optional: snapshot needs no login")

# require_auth ON
fresh_credentials("admin", "s3cret", True)
for action in ("GetSystemDateAndTime", "GetCapabilities", "GetServices", "GetServiceCapabilities", "GetWsdlUrl"):
    ok(onvif(action)[0] == 200, f"required: unauthenticated {action} allowed (ONVIF pre-auth)")
ok(onvif("GetSystemDateAndTime", wsse_text("admin", "wrong"))[0] == 200, "required: GetSystemDateAndTime allowed even with a wrong token")
ok(onvif("GetServicesRequest")[0] == 200, "required: GetServicesRequest alias allowed")
st, body, www = onvif("GetProfiles")
ok(st == 401 and "NotAuthorized" in body and www and www.startswith("Basic"), "required: unauthenticated GetProfiles -> 401 SOAP NotAuthorized + WWW-Authenticate")
ok(onvif("GetStreamUri")[0] == 401 and onvif("GetDeviceInformation")[0] == 401, "required: GetStreamUri / GetDeviceInformation -> 401")
ok(onvif("GetProfiles", wsse_text("admin", "wrong"))[0] == 401, "required: wrong PasswordText -> 401")
ok(onvif("GetProfiles", wsse_text("admin", "s3cret"))[0] == 200, "required: correct PasswordText -> 200")
ok(onvif("GetProfiles", wsse_digest("admin", "s3cret"))[0] == 200, "required: correct PasswordDigest -> 200")
ok(onvif("GetProfiles", wsse_digest("admin", "admin"))[0] == 401, "required: digest of the old default password -> 401")
ok(onvif("GetStreamUri", headers=basic("admin", "s3cret"))[0] == 200, "required: HTTP Basic correct -> 200")
ok(onvif("GetStreamUri", headers=basic("admin", "no"))[0] == 401, "required: HTTP Basic wrong -> 401")
ok(get("/snapshot.jpg")[0] == 401 and get("/snapshot.jpg")[2], "required: snapshot without a login -> 401")
ok(get("/snapshot.jpg", basic("admin", "s3cret"))[0] == 200, "required: snapshot with Basic -> 200")
ok(get("/")[0] == 401 and get("/", basic("admin", "s3cret"))[0] == 200, "required: info page needs the login")
ok(get("/missing")[0] == 404, "unknown path stays 404")
ok("s3cret" not in " ".join(logs) and any("refused" in l for l in logs), "refusals are logged without secrets")

# live change without restart
fresh_credentials("admin", "s3cret", True)
ok(onvif("GetProfiles", wsse_text("admin", "newpw"))[0] == 401, "before live change: new password refused")
oc.CURRENT.set("bob", "newpw", True)
ok(onvif("GetProfiles", wsse_text("bob", "newpw"))[0] == 200 and onvif("GetProfiles", wsse_text("admin", "s3cret"))[0] == 401, "live credential change takes effect on the running server")
ok("<tt:Username>bob</tt:Username>" in onvif("GetUsers", wsse_text("bob", "newpw"))[1], "GetUsers reports the configured user name")
oc.CURRENT.set("admin", None, True)
ok(onvif("GetProfiles", wsse_text("admin", "admin"))[0] == 401, "unreadable saved password + required -> nobody gets in (fails closed)")
fresh_credentials()
httpd.shutdown()

# ================================================================ settings API + cameras.json safety
section("settings API")


class FakeRuntime:
    def __init__(self, spec, log):
        self.spec, self.log = spec, log; self.state = "stopped"; self.detail = ""; self.advertised_ip = ""
        self.onvif_port = self.rtsp_port = self.cdp_port = 0; self.device_xaddr = self.rtsp_url = ""
        self.latest_jpeg = b""; self.frames = 0; self.owns_alias = False; self.alias_iface = ""
    def start(self, discovery, ip, owns, iface):
        self.advertised_ip, self.owns_alias, self.alias_iface = ip, owns, iface
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"
        self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"
        self.state = "running"; self.latest_jpeg = b"\xff\xd8x\xff\xd9"; self.frames = 1
    def stop(self, discovery, release_alias=True):
        self.state = "stopped"


camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
netutil.reusable_addresses = lambda iface, ip, n: ["192.168.1.200", "192.168.1.201"][:n]
netutil.remove_aliases = lambda iface, ips: (True, "")

# an existing install: two cameras already saved, no ONVIF settings at all
cams = [
    {"id": "11111111-1111-1111-1111-111111111111", "name": "Weather Radar", "url": "https://example.com/radar", "source_type": "webpage", "headless": True, "dedicated_ip": True},
    {"id": "22222222-2222-2222-2222-222222222222", "name": "Flight Tracker", "url": "https://example.com/tracker", "source_type": "webpage", "headless": True, "dedicated_ip": True},
]
cams_before = copy.deepcopy(cams)
app_core.save_config({"cameras": copy.deepcopy(cams), "start_on_open": False, "open_at_login": False})
store.clear()
ctl = ui_server.Controller()
ok(oc.CURRENT.snapshot() == ("admin", "admin", False), "upgrade with no ONVIF settings starts as admin / admin, auth optional")
Handler = ui_server.Handler
Handler.controller, Handler.token = ctl, "tok"
api_httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
api_httpd.daemon_threads = True
Handler.httpd = api_httpd
threading.Thread(target=api_httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{api_httpd.server_address[1]}"


def req(method, path, body=None, auth=True, headers=None):
    r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth: r.add_header("X-Auth-Token", "tok")
    if body is not None: r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items(): r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            raw = resp.read(); return resp.status, (json.loads(raw) if raw else None), raw.decode()
    except urllib.error.HTTPError as e:
        raw = e.read(); 
        try: return e.code, json.loads(raw), raw.decode()
        except ValueError: return e.code, None, raw.decode()


P = "/api/settings/onvif-credentials"
st, data, _ = req("GET", P)
ok(st == 200 and data == {"username": "admin", "using_default_password": True, "has_custom_password": False, "require_auth": False}, "GET returns admin, default password, require_auth False")
ok(req("GET", P, auth=False)[0] == 401 and req("POST", P, {"username": "x"}, auth=False)[0] == 401, "routes need the auth token")
ok(req("GET", P, headers={"Origin": "http://evil.example"})[0] == 403, "cross-origin request is refused")
ok(req("GET", P, headers={"Host": "evil.example:80"})[0] == 403, "bad Host header is refused")
st, state, _ = req("GET", "/api/state")
ok(state["onvif_credentials"] == data, "/api/state includes onvif_credentials")

st, data, raw = req("POST", P, {"username": "viewer", "password": "Sup3r Secret!", "require_auth": True})
ok(st == 200 and data == {"username": "viewer", "using_default_password": False, "has_custom_password": True, "require_auth": True}, "POST saves username + custom password + require_auth")
ok("Sup3r" not in raw and "password" not in data, "POST response never contains the password")
ok(store.get(oc.KEYCHAIN_ACCOUNT) == "Sup3r Secret!", "password went to the Keychain (onvif_password)")
ok(oc.CURRENT.snapshot() == ("viewer", "Sup3r Secret!", True), "running ONVIF credentials updated live")
on_disk = json.load(open(app_core.config_path()))
ok(on_disk["onvif_username"] == "viewer" and on_disk["onvif_require_auth"] is True and on_disk["onvif_password_saved"] is True, "non-secret settings saved as top-level keys")
ok("Sup3r" not in open(app_core.config_path()).read(), "password is not in cameras.json")
ok(on_disk["cameras"] == cams_before, "camera entries in cameras.json are byte-for-byte unchanged")
st, got, raw = req("GET", P)
ok(got == data and "Sup3r" not in raw, "GET after save reveals no password")
ok("Sup3r" not in json.dumps(req("GET", "/api/state")[1]), "/api/state reveals no password")
ok(not any("Sup3r" in l for l in ctl.logs), "the password is never logged")

st, data, _ = req("POST", P, {"username": "viewer2"})
ok(st == 200 and data["username"] == "viewer2" and data["has_custom_password"] and oc.CURRENT.snapshot() == ("viewer2", "Sup3r Secret!", True), "username-only change keeps the saved password")
st, data, _ = req("POST", P, {"password": ""})
ok(st == 200 and data["has_custom_password"] and store.get(oc.KEYCHAIN_ACCOUNT) == "Sup3r Secret!", "blank password keeps the saved one")
st, data, _ = req("POST", P, {"require_auth": False})
ok(st == 200 and data["require_auth"] is False and oc.CURRENT.snapshot()[2] is False and data["username"] == "viewer2", "require_auth toggles alone")
st, data, _ = req("POST", P, {"password": "admin"})
ok(st == 200 and data["using_default_password"] and not data["has_custom_password"] and oc.KEYCHAIN_ACCOUNT not in store and oc.CURRENT.snapshot()[1] == "admin", "setting the password to 'admin' clears the Keychain item")
req("POST", P, {"password": "another-one"})
ok(store.get(oc.KEYCHAIN_ACCOUNT) == "another-one", "custom password saved again")
st, data, _ = req("POST", P, {"reset_default": True})
ok(st == 200 and data["username"] == "admin" and data["using_default_password"] and oc.KEYCHAIN_ACCOUNT not in store, "reset_default -> admin, default password, Keychain cleared")
ok(oc.CURRENT.snapshot()[:2] == ("admin", "admin"), "reset applies live: admin / admin")
for bad in ({"username": ""}, {"username": "a:b"}, {"username": "x" * 65}, {"password": "p" * 200}, {"password": "a\x00b"}):
    st, data, _ = req("POST", P, bad)
    ok(st == 400 and "error" in data, f"invalid input rejected with 400: {list(bad.items())[0][0]}")
ok(req("POST", P, {"require_auth": "yes", "username": "ok"})[1]["require_auth"] is True, "require_auth is coerced to a bool")
req("POST", P, {"reset_default": True, "require_auth": False})

# Keychain failure leaves everything unchanged
real = unifi.subprocess.run
unifi.subprocess.run = lambda a, **k: subprocess.CompletedProcess(a, 0, "", "") if a[:2] == [unifi.SECURITY, "-i"] else fake_run(a, **k)
before = copy.deepcopy(json.load(open(app_core.config_path())))
st, data, raw = req("POST", P, {"username": "nope", "password": "unsaved-pw"})
ok(st == 409 and "unsaved-pw" not in raw, "Keychain failure -> 409 and the password is not echoed")
ok(json.load(open(app_core.config_path())) == before and oc.CURRENT.snapshot()[0] == "admin", "failed save changes nothing")
unifi.subprocess.run = real

# an app restart picks the saved credentials back up
req("POST", P, {"username": "kept", "password": "persist-me", "require_auth": True})
oc.CURRENT.set("admin", "admin", False)
ctl2_config = app_core.load_config()
ok(oc.apply_to_live(ctl2_config) and oc.CURRENT.snapshot() == ("kept", "persist-me", True), "saved credentials reload from settings + Keychain on startup")
ok(ctl2_config["cameras"] == cams_before, "cameras still untouched after several credential changes")

# ================================================================ NVR presets
section("NVR presets")
info = {"id": "c1", "name": "Weather Radar", "ip": "192.168.1.200", "onvif_port": 8100, "rtsp_port": 8600, "width": 1280, "height": 720, "fps": 10}
req("POST", P, {"reset_default": True, "require_auth": False})
st, configs, raw = req("GET", "/api/nvr/configs")
ok(st == 200, "/api/nvr/configs works")
req("POST", "/api/cameras/start-all", {}); 
import time; time.sleep(0.5)
configs = req("GET", "/api/nvr/configs")[1]["cameras"]
ok(configs and configs[0]["credentials"]["username"] == "admin" and configs[0]["credentials"]["using_default_password"], "configs expose admin / default through the API")
default_cfg = nvr.camera_config(info, {"username": "admin", "using_default_password": True, "require_auth": False})
text = json.dumps(default_cfg, ensure_ascii=False)
ok("admin / admin (default \u2014 change in Settings \u2192 ONVIF Camera Credentials)" in text, "default presets say: admin / admin (default \u2014 change in Settings)")
for pid in ("blueiris", "synology", "scrypted", "homeassistant"):
    fields = {f["label"]: f["value"] for f in default_cfg["presets"][pid]["fields"]}
    ok(fields.get("ONVIF user name") == "admin" and fields.get("ONVIF password") == "admin", f"{pid} preset lists admin / admin")
for pid in ("blueiris", "synology", "scrypted", "homeassistant"):
    ok("ONVIF login:" in " ".join(default_cfg["presets"][pid]["steps"]), f"{pid} steps carry the credential note")
ok(default_cfg["auth"] == "optional" and "No login" not in text and "does not check credentials" not in text, "presets no longer claim there is no login")
custom_cfg = nvr.camera_config(info, {"username": "viewer", "using_default_password": False, "require_auth": True})
ctext = json.dumps(custom_cfg, ensure_ascii=False)
ok("viewer / <your ONVIF password>" in ctext and "viewer / admin" not in ctext, "custom presets show <username> / <your ONVIF password>")
ok(custom_cfg["auth"] == "required" and {f["label"]: f["value"] for f in custom_cfg["presets"]["blueiris"]["fields"]}["ONVIF password"] == "<your ONVIF password>", "custom preset field never holds the real password")
req("POST", P, {"username": "viewer", "password": "leak-test-pw", "require_auth": True})
leak = json.dumps(req("GET", "/api/nvr/configs")[1]) + json.dumps(req("GET", "/api/state")[1])
ok("leak-test-pw" not in leak and "viewer / <your ONVIF password>" in leak, "configs and state with a custom password never leak it")
ok(nvr.camera_config(info)["credentials"]["username"] == "admin", "camera_config without credentials falls back to admin / admin")
ok(nvr.build_configs([info], "", {"username": "z", "using_default_password": True})[0]["credentials"]["username"] == "z", "build_configs passes credentials through")
req("POST", P, {"reset_default": True, "require_auth": False})

# ================================================================ UI + docs
section("UI and docs")
html = open(os.path.join(ROOT, "ui", "index.html")).read()
js = open(os.path.join(ROOT, "ui", "app.js")).read()
css = open(os.path.join(ROOT, "ui", "styles.css")).read()
readme = open(os.path.join(ROOT, "README.md")).read()
for ident in ("onvifCredsForm", "ocUsername", "ocPassword", "ocRequire", "ocSave", "ocReset", "ocStatus"):
    ok(f'id="{ident}"' in html, f"index.html has #{ident}")
ok("ONVIF Camera Credentials" in html and "Default credentials are <code>admin</code> / <code>admin</code> unless you edit them here" in html, "settings card has the helper line")
ok('data-toggle="ocPassword"' in html and "Require ONVIF authentication" in html and "Reset to Default (admin / admin)" in html and "Save Credentials" in html, "eye toggle, require switch, Save and Reset buttons present")
ok(html.count("data-cred-hint") >= 3 and "Newly added cameras can take a few minutes to show up in UniFi Protect" in html, "NVR tabs show a credential hint; UniFi tab notes the few-minutes delay")
ok("admin (default)" in js and "saved in Keychain" in js and "/api/settings/onvif-credentials" in js, "app.js placeholders and API path")
oc_js = js[js.index("// ---------- ONVIF camera credentials"):js.index("// ---------- logs ----------")]
ok("innerHTML" not in oc_js and "insertAdjacentHTML" not in oc_js and "textContent" in oc_js and "el(" in oc_js, "credential UI code never uses innerHTML (textContent / el() only)")
ok("password: " not in oc_js.replace("body.password = typed", ""), "the page only ever sends a typed password and never renders one")
ok(js.count("{") == js.count("}") and css.count("{") == css.count("}"), "JS and CSS braces balance")
ok(real_run(["node", "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True).returncode == 0, "app.js passes node --check")
cred_css = css[css.index("ONVIF camera credentials (Settings)"):]
ok("var(--" in cred_css and not re.search(r"#[0-9a-fA-F]{3,8}\b", cred_css), "credential CSS uses theme variables only (dark + light)")
build_sh = open(os.path.join(ROOT, "build_app.sh")).read()
ok("onvif_credentials.py" in build_sh, "build_app.sh bundles onvif_credentials.py (the app imports it)")
ok("admin" in readme and "Settings → ONVIF Camera Credentials" in readme and "macOS Keychain" in readme, "README documents admin / admin and where to change it")
ok("Quick Start: Adding Cameras" in readme and "a few minutes to show up in UniFi Protect" in readme, "README quick start notes the few-minutes delay")
ok("Restrict to Local Access Only" in readme and "not** a UI.com cloud sign-in" in readme and "Settings → Control Plane → Integrations" in readme and "Copy the full key immediately" in readme, "README has the UniFi local-admin + API key steps")
ok("NVRs → UniFi Protect" in readme and "Local Username" in readme, "README explains the NVRs → UniFi Protect tab")

api_httpd.shutdown()
ctl.close()
passed = sum(results)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
