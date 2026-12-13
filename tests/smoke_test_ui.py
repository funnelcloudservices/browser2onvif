
import json, os, sys, tempfile, threading, time, urllib.request, urllib.error
tmp = tempfile.mkdtemp(); os.environ["HOME"] = tmp
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [D]
import ui_server, camera, netutil, app_core
from http.server import ThreadingHTTPServer

class FakeRuntime:
    def __init__(self, spec, log):
        self.spec, self.log = spec, log; self.state = "stopped"; self.detail = ""; self.advertised_ip = ""
        self.onvif_port = self.rtsp_port = self.cdp_port = 0; self.device_xaddr = self.rtsp_url = ""
        self.latest_jpeg = b""; self.frames = 0; self.owns_alias = False; self.alias_iface = ""
    def start(self, discovery, ip, owns, iface):
        self.advertised_ip, self.owns_alias, self.alias_iface = ip, owns, iface
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"
        self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"
        self.state = "running"; self.latest_jpeg = b"\xff\xd8fakejpeg\xff\xd9"; self.frames = 1
    def apply_spec(self, spec): self.spec = spec
    def stop(self, discovery, release_alias=True):
        self.state = "stopped"; self.latest_jpeg = b""
        if not release_alias: self.owns_alias = False  # mirrors camera.CameraRuntime.stop
camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
netutil.reusable_addresses = lambda iface, ip, n: ["192.168.1.200", "192.168.1.201"][:n]
removed = []
netutil.remove_aliases = lambda iface, ips: (removed.extend(ips) or True, "")

ctl = ui_server.Controller()
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok123", httpd
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"

def req(method, path, body=None, auth=True):
    r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode())
    if auth: r.add_header("X-Auth-Token", "tok123")
    if body is not None: r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=5) as resp: return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e: return e.code, e.read(), e.headers

ok = lambda cond, msg: print(("PASS " if cond else "FAIL ") + msg)
s, b, h = req("GET", "/"); ok(s == 200 and b"app.js" in b, "GET / serves index.html")
for f in ("/styles.css", "/app.js"): ok(req("GET", f)[0] == 200, "GET " + f)
ok(req("GET", "/api/state", auth=False)[0] == 401, "API without token -> 401")
ok(req("GET", "/api/state?token=wrong", auth=False)[0] == 401, "wrong token -> 401")
ok(req("GET", "/api/state?token=tok123", auth=False)[0] == 200, "query token accepted")
ok(req("GET", "/../ui_server.py")[0] == 404, "no path traversal")
s, b, _ = req("POST", "/api/cameras", {"name": "Weather Radar", "url": "radar.example.com"}); a = json.loads(b)
ok(s == 201 and a["url"] == "https://radar.example.com" and a["dedicated_ip"] is True, "add camera (scheme added, dedicated default)")
s, b, _ = req("POST", "/api/cameras", {"name": "Flight Tracker", "url": "https://tracker.example", "headless": False, "view_only": True}); bb = json.loads(b)
ok(req("POST", "/api/cameras", {"name": "", "url": "x"})[0] == 400, "validation -> 400")
cfg = json.load(open(app_core.config_path()))
ok(set(cfg["cameras"][0]) == {"id","name","url","headless","view_only","dedicated_ip"}, "cameras.json spec keys match Tk app")
ok(oct(os.stat(app_core.config_path()).st_mode & 0o777) == "0o600", "cameras.json chmod 600")
s, b, _ = req("GET", f"/api/cameras/{a['id']}/snapshot"); ok(s == 204, "snapshot stopped -> 204")
ok(req("GET", "/api/cameras/00000000-0000-0000-0000-000000000000/snapshot")[0] == 404, "snapshot unknown -> 404")
ok(req("POST", "/api/cameras/start-all")[0] == 200, "start-all accepted"); time.sleep(0.5)
st = json.loads(req("GET", "/api/state")[1])
c0, c1 = st["cameras"]
ok(c0["state"] == "running" and c0["ip"] == "192.168.1.200" and c1["ip"] == "192.168.1.201", "dedicated IPs assigned in order")
ok(c0["onvif_url"] == "http://192.168.1.200:8100/onvif/device_service" and c1["rtsp_url"] == "rtsp://192.168.1.201:8601/live", "ONVIF 8100+i / RTSP 8600+i")
ok(ctl.runtimes[c1["id"]].cdp_port == 9301, "CDP 9300+i")
ok(st["live"] == 2 and "logs" in st, "state live count + logs")
s, b, h = req("GET", f"/api/cameras/{a['id']}/snapshot"); ok(s == 200 and h["Content-Type"] == "image/jpeg" and b.startswith(b"\xff\xd8"), "snapshot running -> JPEG")
ok(req("PUT", f"/api/cameras/{a['id']}", {"name": "S2", "url": "https://x"})[0] == 409, "edit while running -> 409")
ok(req("POST", f"/api/cameras/{a['id']}/stop")[0] == 200, "stop one"); time.sleep(0.4)
ok(sorted(removed) == ["192.168.1.200"], "alias released on stop")
s, b, _ = req("PUT", f"/api/cameras/{a['id']}", {"name": "Weather Radar 2", "url": "https://x", "headless": True}); ok(s == 200 and json.loads(b)["headless"], "edit when stopped")
ok(req("POST", "/api/settings", {"start_on_open": False})[0] == 200 and json.load(open(app_core.config_path()))["start_on_open"] is False, "settings saved")
ok(req("POST", "/api/unifi/save", {"host": "192.168.1.1", "username": "admin", "password": "", "api_key": ""})[0] == 200, "unifi save (blank secrets keep saved)")
cfg = json.load(open(app_core.config_path())); ok(cfg["unifi_host"] == "192.168.1.1" and "unifi_password_saved" not in cfg, "unifi host saved, no secret flags set")
r = urllib.request.Request(base + "/api/events?token=tok123")
with urllib.request.urlopen(r, timeout=5) as resp:
    first = resp.read1(4096).decode()
ok(resp.headers["Content-Type"] == "text/event-stream" and "event: state" in first, "SSE stream sends state")
ok(req("POST", "/api/cameras", {"name":"x","url":"y"}, auth=True)[0] == 201, "post ok")
r = urllib.request.Request(base + "/api/cameras/stop-all", method="POST", data=b"{}", headers={"X-Auth-Token":"tok123","Origin":"http://evil.example"})
try: code = urllib.request.urlopen(r, timeout=5).status
except urllib.error.HTTPError as e: code = e.code
ok(code == 403, "cross-origin POST blocked")
# ---- polish: icon, restart, logs clear ----
s, b, h = req("GET", "/icon.png"); ok(s == 200 and h["Content-Type"] == "image/png" and b[:8] == b"\x89PNG\r\n\x1a\n", "GET /icon.png -> image/png")
ok(req("POST", f"/api/cameras/{bb['id']}/start")[0] == 200, "start Flight Tracker for restart test"); time.sleep(0.4)
rt_before = ctl.runtimes[bb["id"]]
before = (rt_before.advertised_ip, rt_before.onvif_port, rt_before.rtsp_port, rt_before.cdp_port, rt_before.owns_alias)
removed.clear()
ok(req("POST", f"/api/cameras/{bb['id']}/restart")[0] == 200, "restart accepted"); time.sleep(0.5)
rt_after = ctl.runtimes[bb["id"]]
after = (rt_after.advertised_ip, rt_after.onvif_port, rt_after.rtsp_port, rt_after.cdp_port, rt_after.owns_alias)
ok(rt_after is rt_before and after == before and rt_after.state == "running", f"restart keeps IP/ports/alias {after}")
ok(removed == [], "restart does not release the dedicated IP alias")
ok(any("Restarting" in line for line in ctl.logs), "restart logged")
ok(req("POST", "/api/cameras/00000000-0000-0000-0000-000000000000/restart")[0] == 404, "restart unknown -> 404")
ok(req("POST", f"/api/cameras/{a['id']}/restart")[0] == 200, "restart of a stopped camera starts it"); time.sleep(0.4)
ok(ctl.runtimes[a["id"]].state == "running", "stopped camera running after restart")
log_size_before = os.path.getsize(app_core.log_path())
ok(len(ctl.logs) > 0 and req("POST", "/api/logs/clear")[0] == 200, "logs clear accepted")
st2 = json.loads(req("GET", "/api/state")[1])
ok(len(ctl.logs) == 0 and st2["logs"] == [], "in-memory log buffer emptied")
ok(os.path.getsize(app_core.log_path()) == log_size_before and log_size_before > 0, "on-disk log file untouched")
ok(req("POST", "/api/logs/clear", auth=False)[0] == 401, "logs clear needs token")
ok(req("DELETE", f"/api/cameras/{bb['id']}")[0] == 200, "delete camera")
ok(req("POST", "/api/shutdown")[0] == 200, "shutdown"); time.sleep(1.5)
ok(ctl.closed, "controller closed on shutdown")
print("log lines:", len(ctl.logs))
