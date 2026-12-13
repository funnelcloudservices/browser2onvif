#!/usr/bin/env python3
"""End-to-end tests for Mac window/display capture, run on Linux with a mocked b2o-screencap.

Real camera.CameraRuntime, real ffmpeg -> rtsp_server/onvif_server on 127.0.0.1; only discovery,
netutil address management and the ScreenCaptureKit helper are faked.
"""
import json, os, shutil, stat, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp = tempfile.mkdtemp(prefix="b2o-test-")
os.environ["HOME"] = tmp
mockdir = os.path.join(tmp, "mock"); os.makedirs(mockdir)
os.environ["MOCK_DIR"] = mockdir
helper = os.path.join(mockdir, "b2o-screencap")
shutil.copy(os.path.join(HERE, "mock_screencap.py"), helper)
os.chmod(helper, 0o755)
os.environ["BROWSER2ONVIF_SCREENCAP"] = helper
os.environ["BROWSER2ONVIF_FFMPEG"] = shutil.which("ffmpeg") or ""
for name, size, color in (("a.jpg", "640x360", "teal"), ("b.jpg", "800x600", "orange")):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}", "-frames:v", "1",
                    os.path.join(mockdir, name)], check=True)
FRAME_A = open(os.path.join(mockdir, "a.jpg"), "rb").read()
FRAME_B = open(os.path.join(mockdir, "b.jpg"), "rb").read()
def set_permission(on): open(os.path.join(mockdir, "permission"), "w").write("1" if on else "0")
set_permission(True)

sys.path[:0] = [ROOT]
import app_core  # noqa: E402
# Pre-existing cameras.json written by the current app: no source_type anywhere.
LEGACY = {"id": "11111111-2222-3333-4444-555555555555", "name": "Weather Radar", "url": "https://radar.example",
          "headless": False, "view_only": True, "dedicated_ip": True}
os.makedirs(os.path.dirname(app_core.config_path()), exist_ok=True)
json.dump({"cameras": [dict(LEGACY)], "start_on_open": False, "open_at_login": False}, open(app_core.config_path(), "w"))

import camera, discovery, netutil, ui_server  # noqa: E402
camera.PERMISSION_POLL_SECONDS = 0.3   # an offline camera re-checks Screen Recording this often
assert camera.__file__.startswith(ROOT + "/camera.py") or camera.__file__ == os.path.join(ROOT, "camera.py"), camera.__file__

FAKE_DISCOVERIES = []
class FakeDiscovery:
    def __init__(self, log): self.cams = []; FAKE_DISCOVERIES.append(self)
    def start(self, ip): return None
    def add(self, cam): self.cams.append(cam); self.all_seen = getattr(self, 'all_seen', []) + [cam]
    def remove(self, cam): self.cams = [c for c in self.cams if c is not cam]
    def stop(self): pass
discovery.Discovery = FakeDiscovery
netutil.primary_interface = lambda: ("lo", "127.0.0.1")
netutil.subnet_mask = lambda iface: "255.0.0.0"
netutil.mac_address = lambda iface: "02:00:00:00:00:01"
netutil.reusable_addresses = lambda iface, ip, n: []
netutil.candidate_addresses = lambda ip, n: []
netutil.remove_aliases = lambda iface, ips: (True, "")

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

def wait_for(pred, timeout=8.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred(): return True
        time.sleep(step)
    return False

def alive(pid):
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    # zombie check
    try:
        with open(f"/proc/{pid}/stat") as f: return f.read().split(")")[-1].split()[0] != "Z"
    except OSError: return False
    return True

ctl = ui_server.Controller()
from http.server import ThreadingHTTPServer
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"

def req(method, path, body=None, auth=True, headers=None):
    r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth: r.add_header("X-Auth-Token", "tok")
    if body is not None: r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items(): r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp: return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e: return e.code, e.read(), e.headers
def jget(path): return json.loads(req("GET", path)[1])
def cam_state(cid): return next(c for c in jget("/api/state")["cameras"] if c["id"] == cid)

print("== backwards compatibility")
st = jget("/api/state")
c0 = st["cameras"][0]
ok(c0["source_type"] == "webpage" and c0["source_label"] == "Webpage", "legacy camera without source_type -> webpage")
ok(c0["target"] == LEGACY["url"] and c0["url"] == LEGACY["url"] and c0["view_only"] is True, "legacy camera keeps url/view_only, target = url")
ok(c0["mode"] == "Chrome window, view only" and c0["fps"] == camera.FPS == 10, "webpage mode text + fps 10 unchanged")
rt = camera.CameraRuntime(dict(LEGACY), lambda *_: None)
ok(rt.source_type == "webpage" and rt.fps == 10 and rt.url == LEGACY["url"], "CameraRuntime defaults to webpage at 10 fps")
ok(camera.source_type({"source_type": "bogus"}) == "webpage", "unknown source_type falls back to webpage")
s, b, _ = req("POST", "/api/cameras", {"name": "Radar", "url": "radar.example"})
web = json.loads(b)
ok(s == 201 and set(web) == {"id", "name", "url", "headless", "view_only", "dedicated_ip"}, "new webpage spec has exactly the old keys (no source_type written)")
cfg = json.load(open(app_core.config_path()))
ok(cfg["cameras"][0] == LEGACY, "legacy entry in cameras.json untouched after saving another camera")
ok(oct(os.stat(app_core.config_path()).st_mode & 0o777) == "0o600", "cameras.json stays chmod 600")

print("== capture sources API")
ok(req("GET", "/api/capture/sources", auth=False)[0] == 401, "sources without token -> 401")
ok(req("GET", "/api/capture/sources?token=nope", auth=False)[0] == 401, "sources wrong token -> 401")
src = jget("/api/capture/sources")
ok(src["available"] and src["permission"] is True and len(src["displays"]) == 1 and len(src["windows"]) == 2, "sources lists displays + windows")
ok(src["windows"][0] == {"id": 4242, "app": "Safari", "bundle_id": "com.apple.Safari", "title": "Radar", "width": 1400, "height": 900}, "window entry shape")
ok(src["windows"][1]["title"] == "Shopping list", "control characters stripped from window titles")
ok(src["displays"][0]["name"] == "Display 1 (2560\u00d71440)" and src["displays"][0]["main"] is True, "display entry shape")
set_permission(False)
src = jget("/api/capture/sources")
ok(src["available"] and src["permission"] is False and src["windows"] == [] and "error" in src, "no permission -> permission:false, empty lists, error text")
ok(req("POST", "/api/capture/request-permission", auth=False)[0] == 401, "request-permission without token -> 401")
ok(req("POST", "/api/capture/request-permission", {}, headers={"Origin": "http://evil.example"})[0] == 403, "request-permission cross-origin -> 403")
s, b, _ = req("POST", "/api/capture/request-permission")
ok(s == 200 and json.loads(b) == {"granted": False, "opened_settings": False} and os.path.exists(os.path.join(mockdir, "requested")), "request-permission runs helper, reports not granted")
set_permission(True)
ok(json.loads(req("POST", "/api/capture/request-permission")[1])["granted"] is True, "request-permission reports granted")
os.environ["BROWSER2ONVIF_SCREENCAP"] = "/nonexistent/b2o-screencap"
src = jget("/api/capture/sources")
ok(src["available"] is False and "not installed" in src["error"], "missing helper -> available:false with clear error")
os.environ["BROWSER2ONVIF_SCREENCAP"] = helper

print("== validation")
ok(req("POST", "/api/cameras", {"source_type": "window", "name": "W"})[0] == 400, "window without window_id -> 400")
ok(req("POST", "/api/cameras", {"source_type": "window", "name": "W", "window_id": 5})[0] == 400, "window without app -> 400")
ok(req("POST", "/api/cameras", {"source_type": "display", "name": "D", "display_id": 1, "fps": 60})[0] == 400, "fps 60 -> 400")
ok(req("POST", "/api/cameras", {"source_type": "display", "name": "D", "display_id": "x"})[0] == 400, "bad display_id -> 400")
ok(req("POST", "/api/cameras", {"source_type": "camera", "name": "D"})[0] == 400, "unknown source_type -> 400")
ok(req("POST", "/api/cameras", {"source_type": "display", "name": "", "display_id": 1})[0] == 400, "blank name -> 400")

print("== add window + display cameras")
s, b, _ = req("POST", "/api/cameras", {"source_type": "window", "name": "Safari \u2014 Radar", "window_id": 4242, "app_name": "Safari",
                                         "bundle_id": "com.apple.Safari", "window_title": "Radar", "fps": 15, "dedicated_ip": True})
win = json.loads(b)
ok(s == 201 and win["source_type"] == "window" and win["window_id"] == 4242 and win["fps"] == 15 and win["url"] == "", "add window camera")
s, b, _ = req("POST", "/api/cameras", {"source_type": "display", "name": "Display 1", "display_id": 1, "display_name": "Display 1 (2560\u00d71440)", "fps": 24})
disp = json.loads(b)
ok(s == 201 and disp["display_id"] == 1 and disp["fps"] == 24 and disp["dedicated_ip"] is True, "add display camera (dedicated default)")
saved = json.load(open(app_core.config_path()))["cameras"]
ok([c.get("source_type", "webpage") for c in saved] == ["webpage", "webpage", "window", "display"], "cameras.json source types persisted")
cw, cd = cam_state(win["id"]), cam_state(disp["id"])
ok(cw["source_label"] == "App Window" and cw["target"] == "Safari \u2014 Radar" and cw["mode"] == "15 fps", "window card fields")
ok(cd["source_label"] == "Display" and cd["target"] == "Display 1" and cd["mode"] == "24 fps", "display card fields")

print("== start window + display (real ffmpeg / RTSP / ONVIF)")
ok(req("POST", f"/api/cameras/{win['id']}/start")[0] == 200 and req("POST", f"/api/cameras/{disp['id']}/start")[0] == 200, "start accepted")
ok(wait_for(lambda: cam_state(win["id"])["has_frame"] and cam_state(disp["id"])["has_frame"], 15), "both cameras running with frames")
rw, rd = ctl.runtimes[win["id"]], ctl.runtimes[disp["id"]]
ok(rw.fps == 15 and rd.fps == 24 and rw.rtsp.fps == 15, "runtime/rtsp fps follow the camera setting")
ok(rw.cdp_port == 9302 and rw._chrome is None, "no Chrome launched for screen sources")
calls = [json.loads(l) for l in open(os.path.join(mockdir, "calls.log"))]
wcall = next(c for c in calls if c[0] == "--capture-window")
ok(wcall[:6] == ["--capture-window", "4242", "--app", "com.apple.Safari", "--title", "Radar"] and "--exit-on-stdin-eof" in wcall and "--no-cursor" in wcall, f"helper argv for window")
dcall = next(c for c in calls if c[0] == "--capture-display")
ok(dcall[:2] == ["--capture-display", "1"] and dcall[dcall.index("--fps") + 1] == "24", "helper argv for display")
s, b, h = req("GET", f"/api/cameras/{win['id']}/snapshot")
ok(s == 200 and h["Content-Type"] == "image/jpeg" and b in (FRAME_A, FRAME_B), "snapshot returns the helper's JPEG")
seen = set()
wait_for(lambda: (seen.add(rw.latest_jpeg) or len(seen) >= 2), 6, 0.05)
ok(FRAME_A in seen and FRAME_B in seen, "latest_jpeg updates as the helper sends new frames (two sizes)")
cw = cam_state(win["id"])
ok(cw["state"] == "running" and cw["rtsp_url"] == "rtsp://127.0.0.1:8602/live" and cw["onvif_url"] == "http://127.0.0.1:8102/onvif/device_service", "RTSP/ONVIF URLs on 8600+i / 8100+i")
probe = subprocess.run(["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height",
                        "-of", "json", "rtsp://127.0.0.1:8602/live"], capture_output=True, text=True, timeout=30)
try: streams = json.loads(probe.stdout).get("streams", [])
except json.JSONDecodeError: streams = []
ok(streams and streams[0] == {"codec_name": "h264", "width": 1280, "height": 720}, f"RTSP serves H.264 1280x720 from window frames ({streams or probe.stderr.strip()[:200]})")
with urllib.request.urlopen("http://127.0.0.1:8103/snapshot.jpg", timeout=5) as resp:
    ok(resp.read() in (FRAME_A, FRAME_B), "ONVIF snapshot.jpg serves the display frame")
ok(ctl.runtimes[disp["id"]].frames > 10, "frames written to the encoder")
ok(req("PUT", f"/api/cameras/{win['id']}", {"source_type": "window", "name": "x", "window_id": 1, "app_name": "A"})[0] == 409, "edit while running -> 409")

print("== restart")
pid_before = int(open(os.path.join(mockdir, "pid-4242")).read())
ports_before = (rw.onvif_port, rw.rtsp_port, rw.advertised_ip)
ok(req("POST", f"/api/cameras/{win['id']}/restart")[0] == 200, "restart accepted")
ok(wait_for(lambda: int(open(os.path.join(mockdir, "pid-4242")).read()) != pid_before and cam_state(win["id"])["state"] == "running", 10), "restart spawns a new helper")
ok(wait_for(lambda: not alive(pid_before), 5), "old helper process ended on restart")
ok(ctl.runtimes[win["id"]] is rw and (rw.onvif_port, rw.rtsp_port, rw.advertised_ip) == ports_before, "restart keeps runtime, ports, IP")

print("== stop / helper cleanup")
pid_w = int(open(os.path.join(mockdir, "pid-4242")).read()); pid_d = int(open(os.path.join(mockdir, "pid-1")).read())
ok(req("POST", f"/api/cameras/{win['id']}/stop")[0] == 200, "stop window camera")
ok(wait_for(lambda: cam_state(win["id"])["state"] == "stopped" and not alive(pid_w), 8), "window camera stopped and helper gone")
ok(wait_for(lambda: os.path.exists(os.path.join(mockdir, "exited-4242")), 3), "helper exited cleanly (stdin EOF / SIGTERM)")
ok(req("GET", f"/api/cameras/{win['id']}/snapshot")[0] == 204, "snapshot of stopped camera -> 204")

print("== edit + error/retry")
s, b, _ = req("PUT", f"/api/cameras/{win['id']}", {"source_type": "window", "name": "Gone window", "window_id": 999, "app_name": "Ghost", "fps": 10})
ok(s == 200 and json.loads(b)["window_id"] == 999 and json.loads(b)["fps"] == 10, "edit stopped window camera")
req("POST", f"/api/cameras/{win['id']}/start")
ok(wait_for(lambda: cam_state(win["id"])["state"] == "error", 10), "missing window -> error state")
ok("not available" in cam_state(win["id"])["detail"], f"clear error detail: {cam_state(win['id'])['detail']!r}")
ok(any("Window 999 is not open" in l for l in ctl.logs) and any("Starting it again in 5 seconds" in l for l in ctl.logs), "helper stderr logged + retry scheduled")
req("POST", f"/api/cameras/{win['id']}/stop"); wait_for(lambda: cam_state(win["id"])["state"] == "stopped", 8)
set_permission(False)
s, b, _ = req("PUT", f"/api/cameras/{win['id']}", {"source_type": "window", "name": "Safari", "window_id": 4242, "app_name": "Safari", "bundle_id": "com.apple.Safari"})
req("POST", f"/api/cameras/{win['id']}/start")
ok(wait_for(lambda: cam_state(win["id"])["state"] == "error", 10) and "Screen Recording permission" in cam_state(win["id"])["detail"], "no permission -> clear Screen Recording error")
import socket
def port_open(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close(); return True
    except OSError:
        return False
def mock_calls(flag): return sum(1 for l in open(os.path.join(mockdir, "calls.log")) if flag in l)
# Without permission the camera must go quiet: servers closed and removed from discovery, so an NVR (UniFi Protect)
# sees one steady "offline" instead of connecting to a stream with no video, over and over.
offline_rt = [c for d in FAKE_DISCOVERIES for c in getattr(d, "all_seen", []) if c.spec["id"] == win["id"]][-1]
ok(wait_for(lambda: offline_rt.rtsp is None and offline_rt.onvif is None, 5), "no permission -> RTSP and ONVIF servers are closed")
ok(all(offline_rt not in d.cams for d in FAKE_DISCOVERIES), "no permission -> removed from WS-Discovery (Bye sent)")
ok(not port_open(offline_rt.rtsp_port) and not port_open(offline_rt.onvif_port), "no permission -> RTSP/ONVIF ports refuse connections")
starts = mock_calls("--capture-window")
time.sleep(1.5)
ok(mock_calls("--capture-window") == starts and mock_calls("--check-permission") >= 2, "no permission -> no capture restart loop, only cheap permission checks")
ok("offline" in cam_state(win["id"])["detail"], "detail tells the user the camera is offline until permission is granted")
set_permission(True)
ok(wait_for(lambda: cam_state(win["id"])["state"] == "running", 10), "permission granted -> camera comes back by itself")
ok(wait_for(lambda: port_open(offline_rt.rtsp_port) and port_open(offline_rt.onvif_port), 5) and any(offline_rt in d.cams for d in FAKE_DISCOVERIES), "...servers reopened and re-announced")
req("POST", f"/api/cameras/{win['id']}/stop"); wait_for(lambda: cam_state(win["id"])["state"] == "stopped", 8)
ok(wait_for(lambda: not port_open(offline_rt.rtsp_port) and not port_open(offline_rt.onvif_port), 5), "stop closes the servers")
set_permission(False)
req("POST", f"/api/cameras/{win['id']}/start")
ok(wait_for(lambda: cam_state(win["id"])["state"] == "error", 10) and wait_for(lambda: offline_rt.rtsp is None, 5), "second denied start also goes offline")
req("POST", f"/api/cameras/{win['id']}/stop"); ok(wait_for(lambda: cam_state(win["id"])["state"] == "stopped", 8), "stop while offline waiting ends the camera")
set_permission(True)
s, b, _ = req("PUT", f"/api/cameras/{web['id']}", {"source_type": "display", "name": "Radar display", "display_id": 1})
ok(s == 200 and json.loads(b)["source_type"] == "display", "webpage camera can be switched to a display camera")
s, b, _ = req("PUT", f"/api/cameras/{web['id']}", {"name": "Radar", "url": "https://radar.example"})
ok(s == 200 and set(json.loads(b)) == {"id", "name", "url", "headless", "view_only", "dedicated_ip"}, "...and back to webpage with the original key set")

print("== delete + orphans + shutdown")
ok(req("DELETE", f"/api/cameras/{disp['id']}")[0] == 200, "delete running display camera")
ok(wait_for(lambda: not alive(pid_d), 8), "display helper ended on delete")
ok(all(c["id"] != disp["id"] for c in jget("/api/state")["cameras"]), "display camera removed from state")
fake = subprocess.Popen(["bash", "-c", "exec -a '/tmp/x/b2o-screencap --capture-display 7' sleep 60"])
time.sleep(0.3)
innocent = subprocess.Popen(["sleep", "60"])
camera.kill_orphan_capture_helpers(ctl.log)
ok(wait_for(lambda: fake.poll() is not None, 5) and innocent.poll() is None, "orphan helper killed; unrelated processes untouched")
innocent.kill()
req("POST", f"/api/cameras/{win['id']}/start"); wait_for(lambda: cam_state(win["id"])["has_frame"], 10)
pid_w = int(open(os.path.join(mockdir, "pid-4242")).read())
ok(req("POST", "/api/shutdown")[0] == 200, "shutdown")
ok(wait_for(lambda: ctl.closed and not alive(pid_w), 10), "shutdown stops all helpers")
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
