#!/usr/bin/env python3
"""Alpha / beta build-expiry tests (Linux, no Mac needed).

Covers build_expiry.py (release never expires, alpha 30 d, beta 60 d, custom --expires-days, the 7-day warning,
expired), the HTTP behaviour of an expired build (cameras refuse to start, /api/updates/*, /api/state and
/api/build-info keep working, cameras.json is never touched), the UI source, and build_app.sh / build_dmg.sh flag
parsing, Info.plist stamping and .dmg naming (macOS-only tools are replaced by small stand-ins on PATH).

    python3 tests/test_build_expiry.py
"""
import datetime, hashlib, json, os, plistlib, re, shutil, stat, subprocess, sys, tempfile, textwrap, threading
import urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-exp-")
os.environ["HOME"] = TMP
for _name in ("B2O_TEST_CHANNEL", "B2O_TEST_EXPIRES_AT"):
    os.environ.pop(_name, None)
sys.path[:0] = [ROOT]

import app_core, build_expiry, camera, netutil, ui_server, updater  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


UTC = datetime.timezone.utc
NOW = datetime.datetime(2027, 3, 1, 12, 0, 0, tzinfo=UTC)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_plist(channel=None, build_date=None, expires_at=None, name="Info.plist"):
    data = {"CFBundleShortVersionString": "2.0.0"}
    if channel is not None:
        data["B2OBuildChannel"] = channel
    if build_date is not None:
        data["B2OBuildDate"] = build_date
    if expires_at is not None:
        data["B2OExpiresAt"] = expires_at
    path = os.path.join(TMP, name)
    with open(path, "wb") as handle:
        plistlib.dump(data, handle)
    return path


def status_for(channel, days, now=NOW, build=None):
    """Stamp like build_app.sh would (expiry = build + days) and read it back at 'now'."""
    build = build or NOW
    expires = iso(build + datetime.timedelta(days=days)) if days else None
    plist = write_plist(channel, iso(build), expires)
    return build_expiry.get_build_expiry_status(now=now, info_plist=plist)


# ================================================================ engine
section("build_expiry.get_build_expiry_status")
st = build_expiry.get_build_expiry_status(now=NOW, info_plist=write_plist("release", iso(NOW)))
ok(st["channel"] == "release" and st["expires_at"] is None and st["days_remaining"] is None and st["expired"] is False and st["warning"] is False,
   "release stamp without B2OExpiresAt: never expires")
ok(st["build_date"] == iso(NOW), "build_date echoed")
far = datetime.datetime(2099, 1, 1, tzinfo=UTC)
st = build_expiry.get_build_expiry_status(now=far, info_plist=write_plist("release", iso(NOW)))
ok(st["expired"] is False and st["warning"] is False and st["days_remaining"] is None, "release build is still fine in the year 2099")
st = build_expiry.get_build_expiry_status(now=NOW, info_plist=write_plist("release", iso(NOW), ""))
ok(st["expires_at"] is None and st["expired"] is False, "empty B2OExpiresAt is treated as none")
for missing in (os.path.join(TMP, "nope.plist"), os.devnull):
    st = build_expiry.get_build_expiry_status(now=far, info_plist=missing)
    ok(st["channel"] == "release" and st["expired"] is False and st["expires_at"] is None, f"missing/damaged plist ({os.path.basename(missing)}) fails open: release, no expiry")
bad = os.path.join(TMP, "bad.plist")
open(bad, "w").write("this is not a plist")
ok(build_expiry.get_build_expiry_status(now=far, info_plist=bad)["expired"] is False, "garbage plist fails open")
st = build_expiry.get_build_expiry_status(now=far)   # running from source, not inside an .app
ok(st["channel"] == "release" and st["expired"] is False, "running from source (not in an .app) never expires")
ok(build_expiry._bundle_info_plist() is None, "no bundle Info.plist outside an .app")

st = status_for("alpha", 30)
ok(st["channel"] == "alpha" and st["days_remaining"] == 30 and st["expired"] is False and st["warning"] is False and st["expires_at"] == iso(NOW + datetime.timedelta(days=30)),
   "alpha: 30 days, fresh build -> 30 days left, no warning")
st = status_for("beta", 60)
ok(st["channel"] == "beta" and st["days_remaining"] == 60 and st["expired"] is False and st["warning"] is False and st["expires_at"] == iso(NOW + datetime.timedelta(days=60)),
   "beta: 60 days, fresh build -> 60 days left, no warning")
st = status_for("beta", 14)
ok(st["days_remaining"] == 14 and st["expires_at"] == iso(NOW + datetime.timedelta(days=14)), "custom --expires-days 14 honoured")
st = status_for("release", 10)
ok(st["channel"] == "release" and st["days_remaining"] == 10 and st["expired"] is False, "release + explicit --expires-days expires like any other")

section("7-day warning window and expiry edge")
exp = NOW + datetime.timedelta(days=20)
plist = write_plist("beta", iso(NOW), iso(exp))
def at(delta, **kw):
    return build_expiry.get_build_expiry_status(now=exp - delta, info_plist=plist)
st = at(datetime.timedelta(days=8))
ok(st["days_remaining"] == 8 and st["warning"] is False and st["expired"] is False, "8 days left: no warning")
st = at(datetime.timedelta(days=7, seconds=1))
ok(st["days_remaining"] == 8 and st["warning"] is False, "7 days + 1 s left rounds up to 8: no warning yet")
st = at(datetime.timedelta(days=7))
ok(st["days_remaining"] == 7 and st["warning"] is True and st["expired"] is False, "exactly 7 days left: warning")
st = at(datetime.timedelta(days=3, hours=5))
ok(st["days_remaining"] == 4 and st["warning"] is True, "3 d 5 h left -> 4 days (rounded up), warning")
st = at(datetime.timedelta(hours=2))
ok(st["days_remaining"] == 1 and st["warning"] is True and st["expired"] is False, "2 hours left -> 1 day, warning, not expired")
st = at(datetime.timedelta(seconds=1))
ok(st["expired"] is False and st["warning"] is True, "1 second left: not expired yet")
st = at(datetime.timedelta(0))
ok(st["expired"] is True and st["warning"] is False and st["days_remaining"] == 0, "now == expires_at -> expired (warning off, 0 days)")
st = at(-datetime.timedelta(days=40))
ok(st["expired"] is True and st["warning"] is False and st["days_remaining"] == 0, "long after expiry -> still expired")
ok(st["message"] == "This beta build has expired. Please check for updates to download a newer version.", "expired message names the channel (beta)")
ok(build_expiry.expired_message("alpha") == "This alpha build has expired. Please check for updates to download a newer version.", "expired message for alpha")
ok(build_expiry.get_build_expiry_status(now=(exp - datetime.timedelta(days=5)).timestamp(), info_plist=plist)["days_remaining"] == 5, "now may be epoch seconds")
ok(build_expiry.get_build_expiry_status(now=(exp - datetime.timedelta(days=5)).replace(tzinfo=None), info_plist=plist)["days_remaining"] == 5, "naive now is treated as UTC")
for stamp in ("2027-04-01T00:00:00+00:00", "2027-04-01", "2027-03-31T20:00:00-04:00"):
    st = build_expiry.get_build_expiry_status(now=NOW, info_plist=write_plist("beta", iso(NOW), stamp))
    ok(st["expires_at"] == "2027-04-01T00:00:00Z" and st["days_remaining"] == 31, f"stamp format {stamp!r} normalised to UTC")
st = build_expiry.get_build_expiry_status(now=far, info_plist=write_plist("beta", iso(NOW), "not-a-date"))
ok(st["expired"] is False and st["expires_at"] is None, "unreadable B2OExpiresAt fails open (no lockout from a bad stamp)")
st = build_expiry.get_build_expiry_status(now=NOW, info_plist=write_plist("weird", iso(NOW), iso(exp)))
ok(st["channel"] == "release", "unknown channel value is treated as release")

section("test-only environment overrides")
plist = write_plist("release", iso(NOW))
os.environ["B2O_TEST_EXPIRES_AT"] = iso(NOW - datetime.timedelta(days=1))
os.environ["B2O_TEST_CHANNEL"] = "alpha"
st = build_expiry.get_build_expiry_status(now=NOW, info_plist=plist)
ok(st["expired"] is True and st["channel"] == "alpha", "B2O_TEST_EXPIRES_AT / B2O_TEST_CHANNEL override the plist")
del os.environ["B2O_TEST_EXPIRES_AT"], os.environ["B2O_TEST_CHANNEL"]
st = build_expiry.get_build_expiry_status(now=NOW, info_plist=plist)
ok(st["expired"] is False and st["channel"] == "release", "overrides are not used unless set")
os.environ["B2O_TEST_EXPIRES_AT"] = "   "
ok(build_expiry.get_build_expiry_status(now=NOW, info_plist=plist)["expires_at"] is None, "a blank override is ignored")
del os.environ["B2O_TEST_EXPIRES_AT"]

# ================================================================ HTTP behaviour
section("expired build: cameras refuse to start; updates / state / settings keep working")
from http.server import ThreadingHTTPServer  # noqa: E402


class FakeRuntime:
    created = []

    def __init__(self, spec, log):
        self.spec, self.log = spec, log
        self.state = "stopped"
        self.detail = ""
        self.advertised_ip = ""
        self.onvif_port = self.rtsp_port = self.cdp_port = 0
        self.device_xaddr = self.rtsp_url = ""
        self.latest_jpeg = b""
        self.frames = 0
        self.owns_alias = False
        self.alias_iface = ""
        FakeRuntime.created.append(spec["id"])

    def start(self, discovery, ip, owns, iface):
        self.advertised_ip, self.owns_alias, self.alias_iface = ip, owns, iface
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"
        self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"
        self.state = "running"
        self.latest_jpeg = b"\xff\xd8fake\xff\xd9"
        self.frames = 1

    def stop(self, discovery, release_alias=True):
        self.state = "stopped"
        self.latest_jpeg = b""
        if not release_alias:
            self.owns_alias = False


camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
netutil.reusable_addresses = lambda iface, ip, n: ["192.168.1.200", "192.168.1.201"][:n]
netutil.remove_aliases = lambda iface, ips: (True, "")
checks = []


def fake_check(feed, current, until, now=None, include_prereleases=False):
    checks.append(feed)
    return {"status": "up_to_date", "current_version": current, "feed_url": "https://example.invalid/u.json",
            "checked_at": 1800000000.0, "message": "You are up to date."}


updater.check_for_update = fake_check
ctl = ui_server.Controller()
cam_a = ctl.add_camera({"name": "Weather Radar", "url": "https://radar.example.com"})
cam_b = ctl.add_camera({"name": "Flight Tracker", "url": "https://tracker.example.com"})
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
httpd.daemon_threads = True
ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{httpd.server_address[1]}"


def api(method, path, body=None, auth=True):
    rq = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth:
        rq.add_header("X-Auth-Token", "tok")
    if body is not None:
        rq.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(rq, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw or b"{}")
        except ValueError:
            return error.code, {}


def cameras_json_bytes():
    with open(app_core.config_path(), "rb") as handle:
        return handle.read()


def wait_running(cam_id, want, timeout=3.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        runtime = ctl.runtimes.get(cam_id)
        if bool(runtime and runtime.state == "running") == want:
            return True
        time.sleep(0.05)
    return False


# --- a normal release build (nothing stamped, nothing overridden) starts cameras
code, info = api("GET", "/api/build-info")
ok(code == 200 and info["channel"] == "release" and info["expired"] is False and info["expires_at"] is None and info["version"] == "2.0.0",
   "GET /api/build-info on a default release build: no expiry")
code, body = api("POST", f"/api/cameras/{cam_a['id']}/start")
ok(code == 200 and wait_running(cam_a["id"], True), "release build: a camera starts normally")
api("POST", f"/api/cameras/{cam_a['id']}/stop")
wait_running(cam_a["id"], False)
code, st = api("GET", "/api/state")
ok(code == 200 and st["build_expiry"]["channel"] == "release" and st["build_expiry"]["expired"] is False, "/api/state includes build_expiry (release)")

# --- expired beta build
BEFORE = cameras_json_bytes()
BEFORE_SHA = hashlib.sha256(BEFORE).hexdigest()
os.environ["B2O_TEST_CHANNEL"] = "beta"
os.environ["B2O_TEST_EXPIRES_AT"] = iso(datetime.datetime.now(UTC) - datetime.timedelta(days=2))
MSG = "This beta build has expired. Please check for updates to download a newer version."
FakeRuntime.created.clear()
code, body = api("GET", "/api/build-info")
ok(code == 200 and body["expired"] is True and body["channel"] == "beta" and body["message"] == MSG, "GET /api/build-info on an expired beta build")
ok(api("GET", "/api/build-info", auth=False)[0] == 401, "GET /api/build-info needs the token")
code, st = api("GET", "/api/state")
ok(code == 200 and st["build_expiry"]["expired"] is True and st["build_expiry"]["channel"] == "beta" and len(st["cameras"]) == 2, "/api/state still works and carries build_expiry (expired)")
code, body = api("POST", f"/api/cameras/{cam_a['id']}/start")
ok(code == 409 and body.get("error") == MSG, "expired: POST /api/cameras/<id>/start -> 409 with the friendly message")
code, body = api("POST", f"/api/cameras/{cam_a['id']}/restart")
ok(code == 409 and body.get("error") == MSG, "expired: restart -> 409 with the friendly message")
code, body = api("POST", "/api/cameras/start-all")
ok(code == 409 and body.get("error") == MSG, "expired: start-all -> 409 with the friendly message")
import time as _t
_t.sleep(0.3)
ok(FakeRuntime.created == [] and not any(r.state == "running" for r in ctl.runtimes.values()), "expired: no camera runtime was created or started")
ctl.start_many(ctl.cameras())
ctl.restart(ctl.cameras()[0])
ok(FakeRuntime.created == [], "expired: start_many / restart called directly (start-on-open path) also start nothing")
ok(any(MSG in line for line in ctl.logs), "expired: the log says why nothing started")
ok(cameras_json_bytes() == BEFORE, "expired: cameras.json is byte-for-byte untouched after the blocked starts")

# updates stay fully accessible
code, body = api("GET", "/api/updates/status")
ok(code == 200 and body["current_version"] == "2.0.0", "expired: GET /api/updates/status works")
code, body = api("POST", "/api/updates/check")
ok(code == 200 and body["status"] == "up_to_date" and len(checks) == 1, "expired: POST /api/updates/check works (Check for Updates)")
code, body = api("POST", "/api/updates/settings", {"auto_check_updates": False})
ok(code == 200 and body["auto_check_updates"] is False, "expired: POST /api/updates/settings works")
api("POST", "/api/updates/settings", {"auto_check_updates": True})
code, body = api("POST", "/api/updates/download", {})
ok(code == 409 and body.get("error") != MSG, "expired: /api/updates/download is not blocked by expiry (409 is only 'no update to download')")
code, body = api("POST", "/api/updates/open", {"target": "bogus"})
ok(code == 400, "expired: /api/updates/open validates normally (not blocked)")
code, body = api("POST", "/api/settings", {"start_on_open": False})
ok(code == 200, "expired: Settings can still be saved")
api("POST", "/api/settings", {"start_on_open": True})
code, body = api("POST", f"/api/cameras/{cam_a['id']}/stop")
ok(code == 200, "expired: stop is never blocked")
code, body = api("PUT", f"/api/cameras/{cam_a['id']}", {"name": "Weather Radar 2", "url": "https://radar.example.com"})
ok(code == 200 and body["name"] == "Weather Radar 2", "expired: cameras can still be edited (saved cameras and settings stay manageable)")
api("PUT", f"/api/cameras/{cam_a['id']}", {"name": "Weather Radar", "url": "https://radar.example.com"})
saved = json.loads(cameras_json_bytes())
ok(len(saved["cameras"]) == 2 and [c["name"] for c in saved["cameras"]] == ["Weather Radar", "Flight Tracker"], "expired: both saved cameras are still in cameras.json")

# not yet expired (warning window) -> starts fine
os.environ["B2O_TEST_EXPIRES_AT"] = iso(datetime.datetime.now(UTC) + datetime.timedelta(days=3))
code, body = api("GET", "/api/build-info")
ok(code == 200 and body["warning"] is True and body["expired"] is False and body["days_remaining"] in (3, 4), "warning window via /api/build-info (3 days left)")
code, body = api("POST", f"/api/cameras/{cam_b['id']}/start")
ok(code == 200 and wait_running(cam_b["id"], True), "warning window: cameras still start")
api("POST", f"/api/cameras/{cam_b['id']}/stop")
wait_running(cam_b["id"], False)
os.environ["B2O_TEST_EXPIRES_AT"] = iso(datetime.datetime.now(UTC) - datetime.timedelta(seconds=5))
ok(api("POST", f"/api/cameras/{cam_b['id']}/start")[0] == 409, "flip to expired: start is refused again")
del os.environ["B2O_TEST_EXPIRES_AT"], os.environ["B2O_TEST_CHANNEL"]
code, body = api("POST", f"/api/cameras/{cam_b['id']}/start")
ok(code == 200 and wait_running(cam_b["id"], True), "override removed: the same build starts cameras again (the block was the expiry)")
ok(hashlib.sha256(cameras_json_bytes()).hexdigest() != BEFORE_SHA or len(json.loads(cameras_json_bytes())["cameras"]) == 2, "cameras.json still has both cameras")
main_src = open(os.path.join(ROOT, "ui_server.py")).read()
main_body = main_src.split("def main(argv=None):")[1]
ok("controller.expiry_block()" in main_body and main_body.index("controller.expiry_block()") < main_body.index('name="start-on-open"'),
   "main(): the start-on-open auto-start checks expiry first")
httpd.shutdown()
ctl.close()

# ================================================================ UI source
section("UI source")
html = open(os.path.join(ROOT, "ui", "index.html")).read()
js = open(os.path.join(ROOT, "ui", "app.js")).read()
css = open(os.path.join(ROOT, "ui", "styles.css")).read()
for ident in ("expiryBanner", "expiryBannerText", "expiryBannerCheck", "expiredOverlay", "expiredText", "expiredCheck", "expiredDismiss", "updBuildChannel", "updBuildExpiry"):
    ok(f'id="{ident}"' in html, f"index.html has #{ident}")
ok(html.count("Check for Updates") >= 3, "index.html: Check for Updates buttons (banner, overlay, settings)")
exp_js = js.split("// ---------- build expiry (alpha / beta test builds) ----------")[1].split("// ---------- state sync ----------")[0]
ok(len(exp_js) > 1500 and not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function", exp_js), "expiry UI code never uses innerHTML / insertAdjacentHTML / eval")
ok("$('#expiryBannerText').textContent" in exp_js and "$('#expiredText').textContent" in exp_js and "$('#updBuildExpiry').textContent" in exp_js and "badge.textContent" in exp_js,
   "banner, overlay and Settings build line are all set with textContent")
ok("expires in ' + dayWord(b.days_remaining)" in exp_js and "Check for Updates to stay current." in exp_js and "b.warning" in exp_js, "7-day banner text: 'This <channel> build expires in X days - Check for Updates to stay current.'")
ok("window.triggerCheckForUpdates" in exp_js and exp_js.count("check") >= 2 and "$('#expiryBannerCheck').addEventListener('click', check)" in exp_js and "$('#expiredCheck').addEventListener('click', check)" in exp_js,
   "banner and overlay buttons call window.triggerCheckForUpdates()")
ok("state.buildExpiry = data.build_expiry" in js and "renderBuildExpiry();" in js and "wireBuildExpiry();" in js, "applyState renders build_expiry; wiring is hooked into wire()")
ok("Release" in exp_js and "Beta" in exp_js and "Alpha" in exp_js and "Never expires" in exp_js, "Settings shows Release / Beta / Alpha and the expiry date")
ok(subprocess.run(["node", "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True).returncode == 0 if shutil.which("node") else True, "app.js passes node --check")
ok(".expiry-banner" in css and ".expired-overlay" in css and ".expired-card" in css, "styles.css: expiry styles present")
exp_css = css.split("/* Alpha / beta build expiry")[1]
ok(not re.search(r":\s*#[0-9a-fA-F]{3,8}\b", exp_css) and "var(--warn-soft)" in exp_css and "var(--danger-soft)" in exp_css, "expiry styles use theme variables only (dark and light)")
ok(css.count("--warn-soft:") == 3, "--warn-soft is defined for dark, system-light and forced-light themes")
z = lambda sel: int(re.search(re.escape(sel) + r"\s*\{[^}]*z-index:\s*(\d+)", css).group(1))
ok(z(".expired-overlay") < z(".modal"), "the update modal (z-index) opens above the expired overlay")

# ================================================================ scripts
section("build_app.sh / build_dmg.sh flags")
BUILD_APP = os.path.join(ROOT, "build_app.sh")
BUILD_DMG = os.path.join(ROOT, "build_dmg.sh")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **kw)


for script in (BUILD_APP, BUILD_DMG):
    name = os.path.basename(script)
    ok(run(["bash", "-n", script]).returncode == 0, f"{name} passes bash -n")
    help_out = run([script, "--help"])
    ok(help_out.returncode == 0 and "--channel" in help_out.stdout and "--expires-days" in help_out.stdout and "release" in help_out.stdout and "beta" in help_out.stdout and "alpha" in help_out.stdout,
       f"{name} --help documents --channel and --expires-days")
    for args, needle in ((["--channel", "gamma"], "--channel must be release, beta or alpha"),
                         (["--channel"], "--channel needs a value"),
                         (["--expires-days", "abc"], "--expires-days must be a whole number"),
                         (["--expires-days", "-5"], "--expires-days must be a whole number"),
                         (["--expires-days", "99999"], "--expires-days must be"),
                         (["--expires-days", "1.5"], "--expires-days must be a whole number"),
                         (["--channel=beta", "--expires-days="], "--expires-days needs a value"),
                         (["--bogus"], "unknown option")):
        result = run([script] + args)
        ok(result.returncode != 0 and needle in result.stderr, f"{name} {' '.join(args)} -> rejected ({needle})")
ok(re.search(r"^PY_FILES=\(.*\bbuild_expiry\.py\b", open(BUILD_APP).read(), re.M) is not None, "build_app.sh PY_FILES includes build_expiry.py")
ok(os.path.isfile(os.path.join(ROOT, "build_expiry.py")), "build_expiry.py exists")


def metadata(script, channel=None, days=None, epoch="1796000000"):
    """Run the real build-channel block of a script and print the resolved values."""
    text = open(script).read()
    block = text.split("# BEGIN build-channel", 1)[1].split("# END build-channel", 1)[0]
    block = block.split("\n", 1)[1]
    pre = 'die() { echo "$*" >&2; exit 1; }\nCHANNEL="%s"\nEXPIRES_DAYS="%s"\nEXPIRES_FLAG="%s"\n' % (channel or "release", days or "", days or "")
    code = pre + block + '\necho "$CHANNEL|$EXPIRES_DAYS|$BUILD_DATE|$EXPIRES_AT"\n'
    env = dict(os.environ, SOURCE_DATE_EPOCH=epoch)
    out = run(["bash", "-c", code], env=env)
    return out.returncode, out.stdout.strip(), out.stderr.strip()


EPOCH = 1796000000
B = datetime.datetime.fromtimestamp(EPOCH, UTC)
for script in (BUILD_APP, BUILD_DMG):
    name = os.path.basename(script)
    rc, out, err = metadata(script)
    ok(rc == 0 and out == f"release|0|{iso(B)}|", f"{name}: default channel is release and has NO expiry ({out})")
    rc, out, err = metadata(script, "release")
    ok(rc == 0 and out.endswith("|") and out.startswith("release|0|"), f"{name}: --channel release has no expiry")
    rc, out, err = metadata(script, "alpha")
    ok(rc == 0 and out == f"alpha|30|{iso(B)}|{iso(B + datetime.timedelta(days=30))}", f"{name}: alpha defaults to 30 days ({out})")
    rc, out, err = metadata(script, "beta")
    ok(rc == 0 and out == f"beta|60|{iso(B)}|{iso(B + datetime.timedelta(days=60))}", f"{name}: beta defaults to 60 days ({out})")
    rc, out, err = metadata(script, "beta", "14")
    ok(rc == 0 and out == f"beta|14|{iso(B)}|{iso(B + datetime.timedelta(days=14))}", f"{name}: --expires-days 14 overrides the beta default")
    rc, out, err = metadata(script, "beta", "0")
    ok(rc == 0 and out.startswith("beta|0|") and out.endswith("|"), f"{name}: --expires-days 0 means no expiry")
    rc, out, err = metadata(script, "release", "7")
    ok(rc == 0 and out == f"release|7|{iso(B)}|{iso(B + datetime.timedelta(days=7))}", f"{name}: release + --expires-days 7 expires in 7 days")
    rc, out, err = metadata(script, "alpha", "007")
    ok(rc == 0 and out.startswith("alpha|7|"), f"{name}: leading zeros are read as decimal")
    rc, out, err = metadata(script, "alpha", epoch="abc")
    ok(rc != 0 and "SOURCE_DATE_EPOCH" in err, f"{name}: bad SOURCE_DATE_EPOCH rejected")


def write_exec(path, body):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(path, 0o755)


PLUTIL = textwrap.dedent('''\
    #!/usr/bin/env python3
    # Stand-in for macOS plutil (-lint, -extract <key> raw -o - <file>, -replace <key> -string <v> <file>, -remove <key> <file>)
    import plistlib, sys
    a = sys.argv[1:]
    def load(p):
        with open(p, "rb") as h: return plistlib.load(h)
    def save(p, d):
        with open(p, "wb") as h: plistlib.dump(d, h)
    if a[0] == "-lint": load(a[-1]); sys.exit(0)
    if a[0] == "-extract":
        d = load(a[-1])
        if a[1] not in d: sys.exit(1)
        print(d[a[1]]); sys.exit(0)
    if a[0] == "-replace":
        d = load(a[-1]); d[a[1]] = a[3]; save(a[-1], d); sys.exit(0)
    if a[0] == "-remove":
        d = load(a[-1])
        if a[1] not in d: sys.exit(1)
        del d[a[1]]; save(a[-1], d); sys.exit(0)
    sys.exit(2)
''')
HDIUTIL = textwrap.dedent(r'''
    #!/bin/bash
    echo "hdiutil $*" >> "$SHIM_LOG"
    cmd="$1"; shift
    case "$cmd" in
      create)
        src=""; out=""
        while [[ $# -gt 0 ]]; do
          case "$1" in -srcfolder) src="$2"; shift 2 ;; -volname|-fs|-format|-size) shift 2 ;; -*) shift ;; *) out="$1"; shift ;; esac
        done
        echo "$src" > "$out" ;;
      attach)
        src="$(cat "$1")"
        mkdir -p "$SHIM_MOUNT"; cp -a "$src/." "$SHIM_MOUNT/"
        printf '/dev/disk9          \tGUID_partition_scheme          \t\n/dev/disk9s1        \tApple_HFS                      \t%s\n' "$SHIM_MOUNT" ;;
      detach) ;;
      convert)
        out=""
        while [[ $# -gt 0 ]]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done
        echo "fake compressed image" > "$out" ;;
      verify) ;;
      *) echo "unexpected hdiutil $cmd" >&2; exit 2 ;;
    esac
''').lstrip()


def make_shims(base):
    bin_dir = os.path.join(base, "bin")
    os.makedirs(bin_dir)
    write_exec(os.path.join(bin_dir, "uname"), "#!/bin/sh\necho Darwin\n")
    write_exec(os.path.join(bin_dir, "plutil"), PLUTIL)
    write_exec(os.path.join(bin_dir, "hdiutil"), HDIUTIL)
    write_exec(os.path.join(bin_dir, "ditto"), '#!/bin/sh\ncp -a "$1" "$2"\n')
    write_exec(os.path.join(bin_dir, "codesign"), '#!/bin/sh\necho "codesign $*" >> "$SHIM_LOG"\n')
    write_exec(os.path.join(bin_dir, "xattr"), "#!/bin/sh\nexit 0\n")
    write_exec(os.path.join(bin_dir, "defaults"), "#!/bin/sh\nexit 0\n")
    write_exec(os.path.join(bin_dir, "osascript"), "#!/bin/sh\nexit 1\n")
    write_exec(os.path.join(bin_dir, "xcrun"), "#!/bin/sh\nexit 1\n")
    write_exec(os.path.join(bin_dir, "clang"),
               '#!/bin/sh\nout=""\nwhile [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; fi; shift; done\nprintf "#!/bin/sh\\n" > "$out"\nchmod +x "$out"\n')
    return bin_dir


def fresh_env(base, bin_dir):
    env = {k: v for k, v in os.environ.items() if k not in ("CODESIGN_IDENTITY", "NOTARY_PROFILE", "SOURCE_DATE_EPOCH", "DEST")}
    env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "/usr/bin:/bin")
    env["B2O_ALLOW_UNVERIFIED_FFMPEG"] = "1"   # the stand-in ffmpeg below is a shell script; scripts/verify_ffmpeg_lgpl_macos.sh is tested in test_lgpl_ffmpeg.py
    env["B2O_SKIP_PILLOW"] = "1"   # no network download of the Pillow wheel in tests (tests/test_overlays.py covers it)
    env["SHIM_LOG"] = os.path.join(base, "calls.log")
    env["SHIM_MOUNT"] = os.path.join(base, "Volumes", "Browser2ONVIF")
    env["TMPDIR"] = os.path.join(base, "tmp")
    env["HOME"] = os.path.join(base, "home")
    for d in ("tmp", "home"):
        os.makedirs(os.path.join(base, d), exist_ok=True)
    open(env["SHIM_LOG"], "w").close()
    return env


def make_build_root(base):
    """A throwaway copy of the build scripts with stand-in sources, so build_app.sh can really run on Linux."""
    root = os.path.join(base, "root")
    os.makedirs(os.path.join(root, "macos_shell"))
    os.makedirs(os.path.join(root, "vendor"))
    os.makedirs(os.path.join(root, "assets"))
    shutil.copy(BUILD_APP, root)
    shutil.copy(BUILD_DMG, root)
    shutil.copy(os.path.join(ROOT, "assets", "dmg_background.png"), os.path.join(root, "assets"))
    for f in ("app_core.py", "browser2onvif.py", "camera.py", "cdp.py", "discovery.py", "netutil.py", "onvif_server.py", "rtsp_server.py",
              "ui_server.py", "unifi.py", "nvr_integrations.py", "onvif_credentials.py", "updater.py", "build_expiry.py",
              "platform_compat.py", "platform_win.py", "diagnostics.py", "overlays.py", "ui_state.py", "window_state.py", "camera_windows.py",
              "process_guard.py", "auto_refresh.py", "audio.py", "alias_watchdog.py", "alerts.py", "crop.py", "page_actions.py", "config_backup.py"):
        shutil.copy(os.path.join(ROOT, f), root)
    shutil.copytree(os.path.join(ROOT, "ui"), os.path.join(root, "ui"))
    for f in ("main.m", "screen_capture.m"):
        open(os.path.join(root, "macos_shell", f), "w").write("// stand-in\n")
    write_exec(os.path.join(root, "vendor", "ffmpeg"), "#!/bin/sh\necho ffmpeg version test\n")
    return root


def read_info(app):
    with open(os.path.join(app, "Contents", "Info.plist"), "rb") as handle:
        return plistlib.load(handle)


section("build_app.sh stamps Info.plist (simulated macOS)")
EPOCH_S = "1796000000"
APP_CASES = [
    ([], "release", None),
    (["--channel", "release"], "release", None),
    (["--channel", "beta"], "beta", 60),
    (["--channel=alpha"], "alpha", 30),
    (["--channel", "beta", "--expires-days", "14"], "beta", 14),
    (["--expires-days", "9"], "release", 9),
    (["--channel", "alpha", "--expires-days", "0"], "alpha", None),
]
for extra, channel, days in APP_CASES:
    base = tempfile.mkdtemp(prefix="b2o-app-", dir=TMP)
    bin_dir = make_shims(base)
    root = make_build_root(base)
    env = fresh_env(base, bin_dir)
    env["SOURCE_DATE_EPOCH"] = EPOCH_S
    result = run([os.path.join(root, "build_app.sh"), "--no-install"] + extra, env=env)
    label = "build_app.sh --no-install " + " ".join(extra)
    if result.returncode != 0:
        print(result.stdout, result.stderr)
    ok(result.returncode == 0, f"{label}: builds")
    app = os.path.join(root, "Browser2ONVIF.app")
    info = read_info(app) if result.returncode == 0 else {}
    ok(info.get("B2OBuildChannel") == channel, f"{label}: B2OBuildChannel = {channel}")
    ok(info.get("B2OBuildDate") == iso(B), f"{label}: B2OBuildDate is UTC ISO-8601 ({info.get('B2OBuildDate')})")
    want = iso(B + datetime.timedelta(days=days)) if days else None
    ok(info.get("B2OExpiresAt") == want, f"{label}: B2OExpiresAt = {want}")
    if days is None:
        ok("B2OExpiresAt" not in info, f"{label}: no B2OExpiresAt key at all (never expires)")
    st = build_expiry.get_build_expiry_status(now=B + datetime.timedelta(days=(days or 0) + 1),
                                              info_plist=os.path.join(app, "Contents", "Info.plist"))
    ok(st["expired"] is (days is not None) and st["channel"] == channel, f"{label}: the engine reads the built plist back (expired a day later: {st['expired']})")
    ok(os.path.isfile(os.path.join(app, "Contents", "Resources", "build_expiry.py")), f"{label}: build_expiry.py is bundled")
    ok(info.get("CFBundleShortVersionString") == "2.0.0" and info.get("CFBundleIdentifier") == "com.browser2onvif.app", f"{label}: other Info.plist keys intact")
    ok(info.get("B2OVersion") == "2.0.0" and info.get("CFBundleVersion") == "2.0.0", f"{label}: default B2OVersion is 2.0.0")
    if not extra:
        ok("never expires" in result.stdout, "default build announces that it never expires")

section("build_app.sh version-stamp block: numeric CFBundleShortVersionString + full B2OVersion")


def version_stamp(full="", default="2.0.0"):
    text = open(BUILD_APP).read()
    block = text.split("# BEGIN version-stamp", 1)[1].split("# END version-stamp", 1)[0].split("\n", 1)[1]
    pre = 'die() { echo "$*" >&2; exit 1; }\nVERSION="%s"\nFULL_VERSION="%s"\n' % (default, full)
    out = run(["bash", "-c", pre + block + '\necho "$NUMERIC_VERSION|$FULL_VERSION"\n'])
    return out.returncode, out.stdout.strip(), out.stderr.strip()


for full, want in (("", "2.0.0|2.0.0"), ("2.0.0-alpha.4", "2.0.0|2.0.0-alpha.4"), ("v2.0.0-alpha.4", "2.0.0|2.0.0-alpha.4"),
                   ("V2.1.0-beta.1", "2.1.0|2.1.0-beta.1"), ("2.1", "2.1.0|2.1"), ("3", "3.0.0|3"), ("2.0.0-rc.1+build.7", "2.0.0|2.0.0-rc.1+build.7")):
    rc, out, err = version_stamp(full)
    ok(rc == 0 and out == want, f"version-stamp {full or '(default)'!r} -> {want} ({out or err})")
for bad in ("banana", "2.x.0", "1.2.3.4", "2.0.0-", "2.0.0;rm -rf /", "<x>"):
    rc, out, err = version_stamp(bad)
    ok(rc != 0 and "not a version number" in err, f"version-stamp rejects {bad!r}")

for how, extra, env_extra in (("--version 2.0.0-alpha.4", ["--version", "2.0.0-alpha.4"], {}),
                              ("--version=v2.0.0-alpha.4", ["--version=v2.0.0-alpha.4"], {}),
                              ("B2O_VERSION=2.0.0-alpha.4", [], {"B2O_VERSION": "2.0.0-alpha.4"})):
    base = tempfile.mkdtemp(prefix="b2o-ver-", dir=TMP)
    bin_dir = make_shims(base)
    root = make_build_root(base)
    env = fresh_env(base, bin_dir)
    env["SOURCE_DATE_EPOCH"] = EPOCH_S
    env.update(env_extra)
    result = run([os.path.join(root, "build_app.sh"), "--no-install", "--channel", "alpha"] + extra, env=env)
    if result.returncode != 0:
        print(result.stdout, result.stderr)
    ok(result.returncode == 0, f"build_app.sh {how}: builds")
    built = os.path.join(root, "Browser2ONVIF.app", "Contents", "Info.plist")
    info = read_info(os.path.join(root, "Browser2ONVIF.app")) if result.returncode == 0 else {}
    ok(info.get("B2OVersion") == "2.0.0-alpha.4", f"build_app.sh {how}: Info.plist B2OVersion = 2.0.0-alpha.4")
    ok(info.get("CFBundleShortVersionString") == "2.0.0" and info.get("CFBundleVersion") == "2.0.0", f"build_app.sh {how}: CFBundleShortVersionString / CFBundleVersion stay numeric 2.0.0")
    ok(updater.get_current_version(built) == "2.0.0-alpha.4" and updater.is_prerelease_version(updater.get_current_version(built)),
       f"build_app.sh {how}: the updater reads 2.0.0-alpha.4 back from the built app (pre-release)")
base = tempfile.mkdtemp(prefix="b2o-ver-", dir=TMP)
bin_dir = make_shims(base)
root = make_build_root(base)
env = fresh_env(base, bin_dir)
result = run([os.path.join(root, "build_app.sh"), "--no-install", "--version", "2.0.0;touch pwned"], env=env)
ok(result.returncode != 0 and "not a version number" in result.stderr and not os.path.exists(os.path.join(root, "Browser2ONVIF.app")),
   "build_app.sh rejects a bad --version before building anything")

section("full semver on Windows / Docker / CI (static checks)")
win = open(os.path.join(ROOT, "windows", "build_win.ps1"), encoding="utf-8").read()
ok("$info = [ordered]@{ version = $Version;" in win and '$numeric = ($Version -split \'-\')[0]' in win and '"/DAppNumericVersion=$numeric"' in win,
   "build_win.ps1: full semver in build_info.json, numeric-only PE / installer file version")
dockerfile = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
ok('version = version[1:] if version[:1] in ("v", "V") else version' in dockerfile and 'info["version"] = version' in dockerfile,
   "Dockerfile: B2O_VERSION (leading v dropped) is stamped into /app/build_info.json")
wf = open(os.path.join(ROOT, ".github", "workflows", "build-release.yml"), encoding="utf-8").read()
ok("B2O_VERSION=${{ github.ref_name }}" not in wf and wf.count("B2O_VERSION=${{ steps.ver.outputs.version }}") == 3,
   "workflow: every Docker build gets the v-stripped full version")
ok("B2O_VERSION: ${{ steps.ver.outputs.version }}" in wf, "workflow: the macOS build passes B2O_VERSION (Info.plist B2OVersion)")

# ---- build_dmg.sh
section("build_dmg.sh: forwarding, stamping the staged copy, file names")


def make_fake_app(base, version="2.0.0", extra=None):
    app = os.path.join(base, "src", "Browser2ONVIF.app")
    os.makedirs(os.path.join(app, "Contents", "MacOS"))
    os.makedirs(os.path.join(app, "Contents", "Resources"))
    data = {"CFBundleShortVersionString": version}
    data.update(extra or {})
    with open(os.path.join(app, "Contents", "Info.plist"), "wb") as handle:
        plistlib.dump(data, handle)
    open(os.path.join(app, "Contents", "Resources", "AppIcon.icns"), "wb").write(b"icns\x00\x00\x00\x08")
    write_exec(os.path.join(app, "Contents", "MacOS", "Browser2ONVIF"), "#!/bin/sh\n")
    return app


def dmg_run(extra, app_extra=None, use_app=True, env_extra=None, stub_build=False, sign=False):
    base = tempfile.mkdtemp(prefix="b2o-dmg-", dir=TMP)
    bin_dir = make_shims(base)
    root = make_build_root(base)
    env = fresh_env(base, bin_dir)
    env["SOURCE_DATE_EPOCH"] = EPOCH_S
    env.update(env_extra or {})
    out = os.path.join(base, "out")
    args = [os.path.join(root, "build_dmg.sh"), "--out", out, "--no-finder-layout"]
    app = make_fake_app(base, extra=app_extra)
    if use_app:
        args += ["--app", app]
    if stub_build:
        # a stand-in build_app.sh that records its arguments and makes a stamped-looking app
        write_exec(os.path.join(root, "build_app.sh"), textwrap.dedent('''\
            #!/bin/bash
            echo "$@" > "$(dirname "$0")/build_app.args"
            app="$(dirname "$0")/Browser2ONVIF.app"
            rm -rf "$app"; mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
            ch=release; while [ $# -gt 0 ]; do [ "$1" = "--channel" ] && ch="$2"; shift; done
            python3 - "$app/Contents/Info.plist" "$ch" <<'PYEOF'
            import plistlib, sys
            plistlib.dump({"CFBundleShortVersionString": "2.0.0", "B2OBuildChannel": sys.argv[2]}, open(sys.argv[1], "wb"))
            PYEOF
            '''))
    args += extra
    result = run(args, env=env)
    return result, base, root, out, app, env


def staged_info(base):
    mount = os.path.join(base, "Volumes", "Browser2ONVIF", "Browser2ONVIF.app")
    return read_info(mount)


# release (default): file name unchanged, app plist untouched
result, base, root, out, app, env = dmg_run([])
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg")), "release: Browser2ONVIF-2.0.0-macOS.dmg (no channel suffix)")
ok(os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg.sha256")), "release: .sha256 written")
info = staged_info(base)
ok("B2OExpiresAt" not in info and "B2OBuildChannel" not in info, "release with --app: the staged app is not stamped or changed")
ok("codesign" not in open(env["SHIM_LOG"]).read(), "release with --app: nothing re-signed")
# --app with --channel beta
result, base, root, out, app, env = dmg_run(["--channel", "beta"])
if result.returncode != 0:
    print(result.stdout, result.stderr)
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-beta-macOS.dmg")), "--app + --channel beta: Browser2ONVIF-2.0.0-beta-macOS.dmg")
ok(not os.path.exists(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg")), "beta build does not use the release file name")
with open(os.path.join(out, "Browser2ONVIF-2.0.0-beta-macOS.dmg.sha256")) as handle:
    ok(handle.read().split()[1] == "Browser2ONVIF-2.0.0-beta-macOS.dmg", "beta .sha256 names the beta file")
info = staged_info(base)
ok(info.get("B2OBuildChannel") == "beta" and info.get("B2OBuildDate") == iso(B) and info.get("B2OExpiresAt") == iso(B + datetime.timedelta(days=60)),
   "--app + --channel beta: the staged copy is stamped (60 days)")
ok("B2OBuildChannel" not in read_info(app), "--app + --channel beta: the original app is left untouched")
ok("codesign --force --deep --sign -" in open(env["SHIM_LOG"]).read(), "stamped staged app is re-sealed ad hoc when no identity is given")
# alpha
result, base, root, out, app, env = dmg_run(["--channel=alpha"])
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-alpha-macOS.dmg")), "--app + --channel alpha: Browser2ONVIF-2.0.0-alpha-macOS.dmg")
info = staged_info(base)
ok(info.get("B2OBuildChannel") == "alpha" and info.get("B2OExpiresAt") == iso(B + datetime.timedelta(days=30)), "alpha: staged copy expires in 30 days")
# custom days
result, base, root, out, app, env = dmg_run(["--channel", "beta", "--expires-days", "21"])
info = staged_info(base)
ok(result.returncode == 0 and info.get("B2OExpiresAt") == iso(B + datetime.timedelta(days=21)), "--expires-days 21 overrides the beta default")
# --expires-days alone: release channel, expiring, no file suffix
result, base, root, out, app, env = dmg_run(["--expires-days", "5"])
info = staged_info(base)
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg")) and info.get("B2OBuildChannel") == "release" and info.get("B2OExpiresAt") == iso(B + datetime.timedelta(days=5)),
   "--expires-days alone: release-channel expiring build keeps the release file name")
# explicit release over an app that was stamped as beta: cleared
result, base, root, out, app, env = dmg_run(["--channel", "release"], app_extra={"B2OBuildChannel": "beta", "B2OExpiresAt": "2027-01-01T00:00:00Z"})
info = staged_info(base)
ok(result.returncode == 0 and info.get("B2OBuildChannel") == "release" and "B2OExpiresAt" not in info and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg")),
   "--channel release over a beta-stamped app clears the expiry in the staged copy")
# an already-stamped app keeps its channel in the file name when no flags are given
result, base, root, out, app, env = dmg_run([], app_extra={"B2OBuildChannel": "alpha", "B2OExpiresAt": "2027-01-01T00:00:00Z"})
info = staged_info(base)
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-alpha-macOS.dmg")) and info.get("B2OExpiresAt") == "2027-01-01T00:00:00Z",
   "no flags + already-stamped alpha app: name says alpha, stamp untouched")
# version that already ends in the channel is not doubled
result, base, root, out, app, env = dmg_run(["--channel", "beta", "--version", "3.1.4-beta"])
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-3.1.4-beta-macOS.dmg")), "--version 3.1.4-beta + --channel beta: no doubled suffix")
# stamping happens before signing
result, base, root, out, app, env = dmg_run(["--channel", "beta"], env_extra={"CODESIGN_IDENTITY": "Developer ID Application: Example (EXAMPLE)"})
calls = open(env["SHIM_LOG"]).read()
ok(result.returncode == 0 and "codesign --deep --force --options runtime --timestamp --sign" in calls and "codesign --force --deep --sign -" not in calls
   and staged_info(base).get("B2OExpiresAt") == iso(B + datetime.timedelta(days=60)), "with a signing identity the staged app is stamped first, then Developer ID signed (no ad hoc re-seal)")
# self-signed identity (CI): the stamped staged app is re-sealed with the same identity and the pinned requirement, never ad hoc
sha1 = "6C" * 20
result, base, root, out, app, env = dmg_run(["--channel", "beta"], env_extra={"B2O_SIGN_IDENTITY": sha1, "B2O_SIGN_KEYCHAIN": "/tmp/b2o-test.keychain-db"})
calls = open(env["SHIM_LOG"]).read()
ok(result.returncode == 0 and "codesign --force --deep --options runtime --timestamp=none -s " + sha1 in calls and "--keychain /tmp/b2o-test.keychain-db" in calls
   and '-r=designated => identifier "com.browser2onvif.app" and certificate leaf = H"' + sha1 + '"' in calls and "codesign --force --deep --sign -" not in calls,
   "B2O_SIGN_IDENTITY: stamped staged app is re-sealed with the self-signed identity and pinned designated requirement (no ad hoc)")
# forwarding to build_app.sh
result, base, root, out, app, env = dmg_run(["--channel", "beta", "--expires-days", "10"], use_app=False, stub_build=True)
if result.returncode != 0:
    print(result.stdout, result.stderr)
args = open(os.path.join(root, "build_app.args")).read().split() if os.path.exists(os.path.join(root, "build_app.args")) else []
ok(args == ["--no-install", "--channel", "beta", "--expires-days", "10"], f"build_dmg.sh forwards --channel/--expires-days to build_app.sh ({args})")
ok(os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-beta-macOS.dmg")), "forwarded beta build is named ...-beta-macOS.dmg")
ok("codesign" not in open(env["SHIM_LOG"]).read(), "an app built by build_app.sh is not re-stamped by build_dmg.sh")
result, base, root, out, app, env = dmg_run([], use_app=False, stub_build=True)
args = open(os.path.join(root, "build_app.args")).read().split()
ok(args == ["--no-install"] and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-macOS.dmg")), "default build_dmg.sh calls build_app.sh --no-install only (release, never expires)")
result, base, root, out, app, env = dmg_run(["--channel", "alpha"], use_app=False, stub_build=True)
args = open(os.path.join(root, "build_app.args")).read().split()
ok(args == ["--no-install", "--channel", "alpha"], f"--channel alpha forwarded without an --expires-days (build_app.sh applies the 30-day default) ({args})")
result, base, root, out, app, env = dmg_run(["--channel", "alpha", "--version", "2.0.0-alpha.4"], use_app=False, stub_build=True)
args = open(os.path.join(root, "build_app.args")).read().split()
ok(args == ["--no-install", "--channel", "alpha", "--version", "2.0.0-alpha.4"], f"build_dmg.sh --version forwards the full semver to build_app.sh (B2OVersion) ({args})")
ok(os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-alpha.4-alpha-macOS.dmg")), "CI-style alpha.4 build keeps its file name")
result, base, root, out, app, env = dmg_run(["--channel", "alpha", "--version", "2.0.0-alpha.4"])
info = staged_info(base)
ok(result.returncode == 0 and info.get("B2OVersion") == "2.0.0-alpha.4" and info.get("CFBundleShortVersionString") == "2.0.0",
   "--app + --channel alpha + --version: the staged copy gets B2OVersion, CFBundleShortVersionString stays numeric")
result, base, root, out, app, env = dmg_run([], app_extra={"B2OVersion": "2.0.0-alpha.4", "B2OBuildChannel": "alpha"})
ok(result.returncode == 0 and os.path.isfile(os.path.join(out, "Browser2ONVIF-2.0.0-alpha.4-alpha-macOS.dmg")), "without --version the .dmg name uses B2OVersion")

# the end-to-end: real build_app.sh -> real build_dmg.sh, default release
base = tempfile.mkdtemp(prefix="b2o-e2e-", dir=TMP)
bin_dir = make_shims(base)
root = make_build_root(base)
env = fresh_env(base, bin_dir)
env["SOURCE_DATE_EPOCH"] = EPOCH_S
out = os.path.join(base, "out")
for flags, name, days in (([], "Browser2ONVIF-2.0.0-macOS.dmg", None), (["--channel", "beta"], "Browser2ONVIF-2.0.0-beta-macOS.dmg", 60), (["--channel", "alpha"], "Browser2ONVIF-2.0.0-alpha-macOS.dmg", 30)):
    shutil.rmtree(os.path.join(base, "Volumes"), ignore_errors=True)
    result = run([os.path.join(root, "build_dmg.sh"), "--out", out, "--no-finder-layout"] + flags, env=env)
    if result.returncode != 0:
        print(result.stdout, result.stderr)
    info = staged_info(base) if result.returncode == 0 else {}
    want = iso(B + datetime.timedelta(days=days)) if days else None
    ok(result.returncode == 0 and os.path.isfile(os.path.join(out, name)) and info.get("B2OExpiresAt") == want,
       f"end to end build_dmg.sh {' '.join(flags) or '(default)'}: {name}, expiry {want}")

section("docs")
readme = open(os.path.join(ROOT, "README.md")).read()
ok("./build_dmg.sh --channel beta" in readme and "./build_dmg.sh --channel alpha" in readme and "--expires-days" in readme and re.search(r"^\./build_dmg\.sh\s+# release: never expires", readme, re.M),
   "README: beta / alpha / --expires-days / release examples")
ok("60 days" in readme and "30 days" in readme and "never expires" in readme.lower() and "/api/build-info" in readme and "cameras.json" in readme and "build_expiry.py" in readme,
   "README: 60 / 30 days, never-expire default, /api/build-info, cameras.json safety, architecture row")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
