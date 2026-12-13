#!/usr/bin/env python3
"""Remembered window placement and open-screen UI settings, on every platform.

Covers ui_state.py (server-side UI state; the desktop apps get a new random localhost port every launch, so
localStorage alone resets), window_state.py (multi-monitor geometry clamping + window_state.json), window_tracker.py
(Windows tracker, driven by a fake Win32 backend), GET/PUT /api/ui-state over HTTP (auth + origin rules intact),
and static wiring checks for macos_shell/main.m, windows/launcher.py, browser2onvif.py (Tk) and ui/app.js.
The first drafts of the plain unit cases came from aiserver (qwen2.5-coder:14b); reviewed and rewritten. No network.
"""
import http.client, json, os, re, shutil, stat, sys, tempfile, threading
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp_home = tempfile.mkdtemp(prefix="b2o-winui-test-")
os.environ["HOME"] = tmp_home
os.environ.pop("B2O_DATA_DIR", None)
sys.path[:0] = [ROOT]
import app_core, ui_server, ui_state, window_state, window_tracker  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

def fresh():
    return tempfile.mkdtemp(prefix="b2o-state-", dir=tmp_home)

def tmp_files(folder):
    return [f for f in os.listdir(folder) if f.endswith(".tmp")]

def write(folder, name, text):
    with open(os.path.join(folder, name), "w") as handle:
        handle.write(text)

# ---------------------------------------------------------------- ui_state
d = fresh()
ok(ui_state.load(os.path.join(d, "missing")) == {}, "ui_state.load: missing folder -> {}")
write(d, "ui_state.json", "{not json")
ok(ui_state.load(d) == {}, "ui_state.load: corrupt JSON -> {}")
write(d, "ui_state.json", "[1, 2]")
ok(ui_state.load(d) == {}, "ui_state.load: JSON list -> {}")
write(d, "ui_state.json", "x" * (ui_state.MAX_BYTES + 1))
ok(ui_state.load(d) == {}, "ui_state.load: oversized file -> {}")
write(d, "ui_state.json", "[" * 100000)
ok(ui_state.load(d) == {}, "ui_state.load: absurdly nested JSON -> {}")

d = fresh()
saved = ui_state.save(d, {"view": "bogus", "auto_scroll": 1, "nvr_camera": "../x", "theme": "neon", "nvr_tab": "unifi",
                          "log_filter": "all", "update_feed_open": True, "password": "hunter2", "token": "t", 5: "x"})
ok(saved == {"nvr_tab": "unifi", "log_filter": "all", "update_feed_open": True}, "ui_state.save: unknown keys and invalid values are dropped")
ok("hunter2" not in open(os.path.join(d, "ui_state.json")).read(), "ui_state: unknown (sensitive-looking) fields are never written")
ok(ui_state.sanitize({"auto_scroll": 1}) == {} and ui_state.sanitize({"auto_scroll": False}) == {"auto_scroll": False},
   "ui_state: a bool must be a real bool, not an int")
ok(ui_state.sanitize({"nvr_camera": "a" * 64}) != {} and ui_state.sanitize({"nvr_camera": "a" * 65}) == {}, "ui_state: nvr_camera allows 64 chars, rejects 65")
ok(ui_state.sanitize({"nvr_camera": "cam 1"}) == {} and ui_state.sanitize({"nvr_camera": "c\n"}) == {}, "ui_state: nvr_camera rejects spaces and trailing newline")
ok(ui_state.sanitize({"theme": None}) == {} and ui_state.sanitize({"theme": None}, allow_none=True) == {"theme": None}, "ui_state: null only counts in a patch")
ok(ui_state.sanitize("view") == {} and ui_state.sanitize(None) == {}, "ui_state.sanitize: non-dict -> {}")
d = fresh()
ui_state.save(d, {"view": "logs"})
ui_state.save(d, {"theme": "dark"})
ok(ui_state.load(d) == {"view": "logs", "theme": "dark"}, "ui_state.save: partial patches merge")
ui_state.save(d, {"view": None})
ok(ui_state.load(d) == {"theme": "dark"}, "ui_state.save: null forgets a key")
ok(not tmp_files(d), "ui_state.save: no temp files left behind")
if os.name == "posix":
    ok(stat.S_IMODE(os.stat(os.path.join(d, "ui_state.json")).st_mode) == 0o600, "ui_state.json is private (0600)")
write(d, "ui_state.json", "{broken")
ok(ui_state.save(d, {"view": "nvrs"}) == {"view": "nvrs"} and ui_state.load(d) == {"view": "nvrs"}, "ui_state.save: recovers over a corrupt file")
for bad in ("text", [1], None, 3):
    try:
        ui_state.save(d, bad); ok(False, "ui_state.save rejects a non-object patch %r" % (bad,))
    except ValueError:
        ok(True, "ui_state.save rejects a non-object patch %r" % (bad,))
ok(set(ui_state.SCHEMA) == {"view", "nvr_tab", "nvr_camera", "theme", "log_filter", "auto_scroll", "update_feed_open"},
   "ui_state: only the expected non-sensitive keys are allowed")

# ---------------------------------------------------------------- window_state geometry
M = [(0, 0, 1920, 1040), (-1280, 0, 0, 984), (1920, -300, 3840, 740)]   # primary, left (negative x), right-and-up (negative y)
def R(x, y, w, h): return {"x": x, "y": y, "width": w, "height": h}
def inside(rect, mon): return rect["x"] >= mon[0] and rect["y"] >= mon[1] and rect["x"] + rect["width"] <= mon[2] and rect["y"] + rect["height"] <= mon[3]

ok(window_state.clamp_rect(R(100, 100, 1000, 700), M) == R(100, 100, 1000, 700), "clamp: on-screen rect is kept exactly")
ok(window_state.clamp_rect(R(-1200, 50, 1000, 700), M) == R(-1200, 50, 1000, 700), "clamp: window on a monitor left of primary (negative x) is kept")
ok(window_state.clamp_rect(R(2000, -200, 1000, 700), M) == R(2000, -200, 1000, 700), "clamp: window on a monitor above primary (negative y) is kept")
one = [(0, 0, 1920, 1040)]
c = window_state.clamp_rect(R(5000, 100, 1000, 700), one)
ok(inside(c, one[0]) and c["x"] == 460 and c["y"] == 170, "clamp: unplugged monitor (x=5000) -> centered on the primary")
c = window_state.clamp_rect(R(-1200, 50, 1000, 700), one)
ok(inside(c, one[0]) and (c["width"], c["height"]) == (1000, 700), "clamp: window saved on the left monitor, now unplugged -> on the primary, same size")
c = window_state.clamp_rect(R(10, 10, 100, 100), M)
ok((c["width"], c["height"]) == window_state.MIN_SIZE, "clamp: tiny size grows to the minimum")
c = window_state.clamp_rect(R(100, -300, 9000, 9000), one)
ok(inside(c, one[0]) and (c["width"], c["height"]) == (1920, 1040), "clamp: huge size is limited to the monitor and shifted fully on it")
c = window_state.clamp_rect(None, M)
ok(c == R(400, 150, 1120, 740), "clamp: nothing saved -> default size centered on the primary (%r)" % (c,))
ok(window_state.clamp_rect("junk", one) == window_state.clamp_rect(None, one), "clamp: garbage rect behaves like nothing saved")
ok(window_state.clamp_rect(R(1, 2, 300, 400), [])["width"] == 300, "clamp: no monitors known -> does not raise")
ok(window_state.clamp_rect(None, [])["width"] == 1120, "clamp: no rect and no monitors -> default size")
c = window_state.clamp_rect(R(1880, 1000, 500, 500), one)
ok(inside(c, one[0]) or c["x"] <= 1920 - 100, "clamp: a window with only a sliver showing is pulled back (x=%d)" % c["x"])
c = window_state.clamp_rect(R(1850, 1020, 900, 600), one)
ok(c["x"] <= 1920 - 100 and c["y"] <= 1040 - 80, "clamp: at least 100x80 px stay visible")
c = window_state.clamp_rect(R(100, -500, 1000, 700), one)
ok(c["y"] >= 0, "clamp: the title bar is never above the top of the monitor")
c = window_state.clamp_rect(R(0, 0, 3000, 2000), [(0, 0, 700, 500)])
ok((c["width"], c["height"]) == window_state.MIN_SIZE, "clamp: a monitor smaller than the minimum size -> minimum wins")
for bad in (R(float("nan"), 0, 100, 100), R(0, float("inf"), 100, 100), R(True, 0, 100, 100), R(0, 0, -5, 100), R(0, 0, 100, 0),
            R(10 ** 9, 0, 100, 100), {"x": 1}, None, "x", [1, 2, 3, 4]):
    ok(window_state.coerce_rect(bad) is None, "coerce_rect rejects %r" % (bad,))
ok(window_state.coerce_rect({"x": 1.6, "y": 2.2, "width": 300.4, "height": 200, "maximized": True}) == R(2, 2, 300, 200),
   "coerce_rect rounds floats and ignores extra keys")

# ---------------------------------------------------------------- window_state.json
d = fresh()
ok(window_state.load(d) == {}, "window_state.load: missing file -> {}")
window_state.save(d, R(-1200, -40, 1000, 700), maximized=True)
ok(window_state.load(d) == dict(R(-1200, -40, 1000, 700), maximized=True), "window_state: negative coordinates + maximized round-trip")
window_state.save(d, R(5, 6, 900, 700), key="tk")
ok(window_state.load(d, key="tk")["width"] == 900 and window_state.load(d)["x"] == -1200, "window_state: 'main' and 'tk' sections do not clobber each other")
window_state.save(d, R(7, 8, 1000, 650))
ok(window_state.load(d)["maximized"] is False and window_state.load(d, key="tk")["x"] == 5, "window_state: saving one section keeps the other")
ok(not tmp_files(d), "window_state: no temp files left behind")
if os.name == "posix":
    ok(stat.S_IMODE(os.stat(os.path.join(d, "window_state.json")).st_mode) == 0o600, "window_state.json is private (0600)")
write(d, "window_state.json", "{oops")
ok(window_state.load(d) == {}, "window_state.load: corrupt file -> {}")
window_state.save(d, R(1, 2, 900, 700))
ok(window_state.load(d)["x"] == 1, "window_state.save: recovers over a corrupt file")
for bad in (R(0, 0, -1, 5), None, "x"):
    try:
        window_state.save(d, bad); ok(False, "window_state.save rejects %r" % (bad,))
    except ValueError:
        ok(True, "window_state.save rejects %r" % (bad,))
write(d, "window_state.json", json.dumps({"version": 1, "main": {"x": "a", "y": 1, "width": 5, "height": 5}}))
ok(window_state.load(d) == {}, "window_state.load: wrong types -> {}")
write(d, "window_state.json", json.dumps({"version": 2, "main": R(1, 2, 3, 4)}))
ok(window_state.load(d) == {}, "window_state.load: unknown version -> {}")
write(d, "window_state.json", json.dumps({"version": 1, "main": dict(R(1, 2, 900, 700), maximized="yes")}))
ok(window_state.load(d)["maximized"] is False, "window_state.load: maximized must be a real true")
ok(window_state.load(d) != {} and "cameras" not in open(os.path.join(d, "window_state.json")).read(), "window state never touches cameras.json")

# ---------------------------------------------------------------- window_tracker with a fake Win32 backend
class FakeBackend:
    def __init__(self, monitors=M):
        self.hwnd, self.reading, self.mons, self.placed = None, None, monitors, []
    def find_window(self, title): return self.hwnd
    def get_rect(self, hwnd): return self.reading
    def monitors(self): return self.mons
    def place(self, hwnd, x, y, w, h, maximized):
        self.placed.append((x, y, w, h, maximized)); self.reading = (x, y, w, h, maximized)

d = fresh()
fb = FakeBackend()
tr = window_tracker.WindowTracker(d, backend=fb, interval=0, sleep=lambda s: None)
ok(tr.poll_once() is False and window_state.load(d) == {}, "tracker: no window -> False and nothing saved")
fb.hwnd, fb.reading = 11, (50, 60, 1000, 700, False)
ok(tr.poll_once() is True and fb.placed == [] and window_state.load(d) == {}, "tracker: first sighting with nothing saved places nothing")
fb.reading = (60, 70, 1000, 700, False)
tr.poll_once()
ok(window_state.load(d) == {}, "tracker: a change is not saved on the first poll (debounce)")
tr.poll_once()
ok(window_state.load(d) == dict(R(60, 70, 1000, 700), maximized=False), "tracker: saved once the same reading repeats")
for i in range(5):   # dragging: a different reading on every poll
    fb.reading = (100 + i * 10, 100, 1000, 700, False); tr.poll_once()
ok(window_state.load(d)["x"] == 60, "tracker: a window being dragged is not saved on every poll")
tr.poll_once()
ok(window_state.load(d)["x"] == 140, "tracker: saved when the drag stops")
fb.reading = (140, 100, 1000, 700, True); tr.poll_once(); tr.poll_once()
ok(window_state.load(d)["maximized"] is True and window_state.load(d)["width"] == 1000, "tracker: maximized saved with the normal rectangle")
fb.reading = None; tr.poll_once(); tr.poll_once()
ok(window_state.load(d)["maximized"] is True, "tracker: minimized window keeps the last placement")
fb.reading = (300, 300, 1100, 720, False); tr.poll_once()
tr.stop()
ok(window_state.load(d)["x"] == 300 and tr.stop_event.is_set(), "tracker.stop(): flushes a reading that was not saved yet")

d = fresh()
window_state.save(d, R(-1200, 50, 1000, 700), maximized=True)
fb = FakeBackend()
fb.hwnd, fb.reading = 5, (0, 0, 800, 600, False)
tr = window_tracker.WindowTracker(d, backend=fb, interval=0, sleep=lambda s: None)
tr.poll_once()
ok(fb.placed == [(-1200, 50, 1000, 700, True)], "tracker: restores a negative-coordinate maximized placement (%r)" % (fb.placed,))
tr.poll_once(); tr.poll_once()
ok(window_state.load(d)["x"] == -1200, "tracker: restoring does not corrupt the saved state")

d = fresh()
window_state.save(d, R(-1200, 50, 1000, 700))
fb = FakeBackend(monitors=[(0, 0, 1920, 1040)])
fb.hwnd, fb.reading = 5, (0, 0, 800, 600, False)
tr = window_tracker.WindowTracker(d, backend=fb, interval=0, sleep=lambda s: None)
tr.poll_once()
ok(len(fb.placed) == 1 and 0 <= fb.placed[0][0] <= 920 and 0 <= fb.placed[0][1], "tracker: unplugged monitor -> reopened on the primary monitor (%r)" % (fb.placed,))

class Exploding(FakeBackend):
    def find_window(self, title): raise OSError("win32 hiccup")
tr = window_tracker.WindowTracker(fresh(), backend=Exploding(), interval=0, sleep=lambda s: tr.stop_event.set())
tr.run()
ok(tr.stop_event.is_set(), "tracker.run: a Win32 error does not kill the loop")
ok(not hasattr(window_tracker.Win32Backend, "__nonexistent__") and "ctypes" not in open(os.path.join(ROOT, "window_tracker.py")).read().split("class Win32Backend")[0].replace("ctypes, imported lazily", ""),
   "window_tracker: ctypes is only imported lazily (imports cleanly on macOS/Linux)")

# ---------------------------------------------------------------- HTTP: GET / PUT /api/ui-state
conf = fresh()
app_core.support_dir = lambda: conf
class StubController:
    closed = False
    def log(self, text): pass
ui_server.Handler.controller, ui_server.Handler.token = StubController(), "tok-ui"
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
ui_server.Handler.httpd = httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
port = httpd.server_address[1]

def req(method, path, body=None, token=True, extra=None, host=None, raw=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token: headers["X-Auth-Token"] = "tok-ui"
    payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
    if payload is not None: headers["Content-Type"] = "application/json"
    headers.update(extra or {})
    conn.request(method, path, body=payload, headers=headers)
    res = conn.getresponse(); data = res.read(); conn.close()
    try: return res.status, json.loads(data or b"{}")
    except ValueError: return res.status, {}

ok(req("GET", "/api/ui-state") == (200, {}), "GET /api/ui-state: nothing saved -> 200 {}")
ok(req("PUT", "/api/ui-state", {"view": "logs", "theme": "dark", "evil": "x"}) == (200, {"theme": "dark", "view": "logs"}), "PUT /api/ui-state: saves, drops unknown keys")
ok(req("GET", "/api/ui-state") == (200, {"theme": "dark", "view": "logs"}), "GET /api/ui-state: round trip")
ok(req("PUT", "/api/ui-state", {"view": None, "log_filter": "errors"})[1] == {"theme": "dark", "log_filter": "errors"}, "PUT /api/ui-state: partial merge, null forgets a key")
ok(req("POST", "/api/ui-state", {"auto_scroll": False})[1].get("auto_scroll") is False, "POST /api/ui-state works too")
ok(json.load(open(os.path.join(conf, "ui_state.json")))["theme"] == "dark", "ui_state.json written next to cameras.json (in the support dir)")
ok(not os.path.exists(os.path.join(conf, "cameras.json")), "saving UI state never creates or touches cameras.json")
write(conf, "ui_state.json", "{corrupt")
ok(req("GET", "/api/ui-state") == (200, {}), "GET /api/ui-state: corrupt file never 500s")
ok(req("PUT", "/api/ui-state", {"view": "nvrs"}) == (200, {"view": "nvrs"}), "PUT /api/ui-state: recovers over a corrupt file")
ok(req("PUT", "/api/ui-state", raw="[1,2]")[0] == 400, "PUT /api/ui-state: non-object body -> 400")
ok(req("PUT", "/api/ui-state", raw="not json")[0] == 400, "PUT /api/ui-state: invalid JSON -> 400")
ok(req("GET", "/api/ui-state", token=False)[0] == 401, "GET /api/ui-state: token required")
ok(req("PUT", "/api/ui-state", {"view": "logs"}, token=False)[0] == 401, "PUT /api/ui-state: token required")
ok(req("GET", "/api/ui-state", host="evil.example")[0] == 403, "GET /api/ui-state: foreign Host refused (DNS rebinding)")
ok(req("PUT", "/api/ui-state", {"view": "logs"}, extra={"Origin": "http://evil.example"})[0] == 403, "PUT /api/ui-state: cross-origin write refused")
ok(req("PUT", "/api/ui-state", {"view": "logs"}, extra={"Sec-Fetch-Site": "cross-site"})[0] == 403, "PUT /api/ui-state: cross-site write refused")
ok(req("GET", "/api/ui-state")[1] == {"view": "nvrs"}, "refused writes changed nothing")
httpd.shutdown()

# ---------------------------------------------------------------- real UI: settings survive a relaunch on a NEW port
try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None
chrome = os.environ.get("CHROME_BIN") or next((p for p in (shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser"),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if p and os.path.exists(p)), None)
if sync_playwright is None or not chrome:
    print("SKIP browser checks (playwright or Chrome not available)")
else:
    import time, camera, netutil
    class FakeRuntime:
        def __init__(self, spec, log): self.spec = spec; self.state = "stopped"
    camera.CameraRuntime = FakeRuntime
    netutil.primary_interface = lambda: ("en0", "192.168.1.10")
    conf2 = fresh(); app_core.support_dir = lambda: conf2
    ctl = ui_server.Controller()
    stop = threading.Event(); threading.Thread(target=ctl.state_pump, args=(stop,), daemon=True).start()
    def serve():
        h = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); h.daemon_threads = True
        ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = ctl, "tok", h
        threading.Thread(target=h.serve_forever, daemon=True).start(); return h
    def active(page): return page.evaluate("document.querySelector('.nav-item.active').dataset.view")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
        errors = []
        h1 = serve(); page = browser.new_page(); page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"http://127.0.0.1:{h1.server_address[1]}/?token=tok"); page.wait_for_selector("#logFilter", state="attached"); time.sleep(0.5)
        ok(active(page) == "cameras", "UI: first launch opens Cameras")
        page.click("[data-view=nvrs]"); page.click("[data-nvr-tab=blueiris]"); page.click("[data-view=logs]")
        page.select_option("#logFilter", "errors"); page.uncheck("#autoScroll"); page.click("[data-view=settings]")
        page.click("[data-theme-choice=dark]"); time.sleep(1.2)
        saved_ui = json.load(open(os.path.join(conf2, "ui_state.json")))
        ok(saved_ui == {"auto_scroll": False, "log_filter": "errors", "nvr_tab": "blueiris", "theme": "dark", "view": "settings"}, "UI: changes are debounce-saved to ui_state.json (%r)" % (saved_ui,))
        h1.shutdown(); h1.server_close()
        h2 = serve(); page = browser.new_context().new_page(); page.on("pageerror", lambda e: errors.append(str(e)))   # new port, empty localStorage
        page.goto(f"http://127.0.0.1:{h2.server_address[1]}/?token=tok"); page.wait_for_selector("#logFilter", state="attached"); time.sleep(1.0)
        ok(active(page) == "settings", "UI: relaunch on a new port reopens the same screen")
        ok(page.evaluate("document.documentElement.getAttribute('data-theme')") == "dark", "UI: theme restored")
        page.click("[data-view=logs]")
        ok(page.input_value("#logFilter") == "errors" and not page.is_checked("#autoScroll"), "UI: log filter and auto-scroll restored")
        page.click("[data-view=nvrs]"); time.sleep(0.4)
        ok(page.evaluate("document.querySelector('[data-nvr-tab].active').dataset.nvrTab") == "blueiris", "UI: NVR tab restored")
        ok(not errors, "UI: no JavaScript errors (%r)" % (errors,))
        browser.close()
    stop.set()

# ---------------------------------------------------------------- static wiring
def src(*parts): return open(os.path.join(ROOT, *parts), encoding="utf-8").read()
mm = src("macos_shell", "main.m")
ok("window_state.json" in mm and "Application Support" in mm, "main.m: placement lives in Application Support/Browser2ONVIF/window_state.json")
ok("setFrameAutosaveName" not in mm, "main.m: no NSUserDefaults frame autosave (does not survive re-signed alpha updates)")
for needle in ("B2OLoadWindowState(", "B2OSaveWindowState(", "B2OClampFrame(", "B2OMonitorFrames(", "visibleFrame", "[NSScreen screens]"):
    ok(needle in mm, "main.m uses " + needle)
for hook in ("windowDidMove:", "windowDidResize:", "windowDidEndLiveResize:", "applicationWillTerminate:", "windowShouldClose:"):
    ok(hook in mm, "main.m implements " + hook)
ok(re.search(r"windowShouldClose:.*?saveWindowStateNow", mm, re.S) and re.search(r"applicationShouldTerminate:.*?saveWindowStateNow", mm, re.S),
   "main.m saves immediately on close and on quit")
ok("scheduledTimerWithTimeInterval:0.5" in mm and "stateSaveTimer" in mm, "main.m debounces saves (0.5 s timer)")
ok("restoreZoomed" in mm and "[self.window zoom:nil]" in mm and "toggleFullScreen" in mm, "main.m restores zoomed / full-screen state")
ok("B2OClampFrame(savedFrame, haveSaved" in mm and "setFrame:target" in mm, "main.m clamps the saved frame before showing the window")
code_only = re.sub(r'//[^\n]*|@?"(?:\\.|[^"\\\n])*"', "", mm)   # without comments and string literals
ok(code_only.count("{") == code_only.count("}") and code_only.count("(") == code_only.count(")") and code_only.count("[") == code_only.count("]"),
   "main.m: braces, parentheses and brackets balanced")
ok(mm.count("@implementation") == 1 and mm.count("@interface") == 1 and mm.count("@end") == 2, "main.m: one @interface and one @implementation, both closed")
la = src("windows", "launcher.py")
ok("window_tracker" in la and "WindowTracker(" in la and "tracker.stop()" in la, "Windows launcher starts and stops the window tracker")
wt = src("window_tracker.py")
for needle in ("EnumDisplayMonitors", "GetWindowPlacement", "SetWindowPos", "SW_MAXIMIZE", "rcWork", "SetThreadDpiAwarenessContext"):
    ok(needle in wt, "window_tracker uses " + needle)
tk = src("browser2onvif.py")
ok('key="tk"' in tk and "window_state.clamp_rect" in tk and "_save_window()" in tk.split("def _close")[1][:80], "Tk app restores/saves its geometry via window_state (tk section)")
js = src("ui", "app.js")
for needle in ("/api/ui-state", "b2o_ui_state", "loadUiState", "restoreUiState", "saveUiState"):
    ok(needle in js, "app.js: " + needle)
ok(re.search(r"saveUiState\(\{ view: name \}\)", js) and "nvr_tab" in js and "log_filter" in js and "auto_scroll" in js and "update_feed_open" in js,
   "app.js: view, NVR tab, log filter, auto-scroll and update panel changes are saved")
ok(not re.search(r"saveUiState\([^)]*(password|token|apikey|api_key|secret)", js, re.I), "app.js: never saves credentials")
ok("showView('cameras');\n    await refresh(true);" not in js and "restoreUiState(await loadUiState())" in js, "app.js: restores the saved view on load instead of always opening Cameras")
ok(os.path.isfile(os.path.join(ROOT, "ui_state.py")) and "ui_state.py" in src("build_app.sh") and "window_state.py" in src("build_app.sh"), "build_app.sh bundles ui_state.py and window_state.py into the macOS app")
ok("tests/test_window_ui_state.py" in src(".github", "workflows", "build-release.yml"), "CI runs tests/test_window_ui_state.py")

shutil.rmtree(tmp_home, ignore_errors=True)
failed = results.count(False)
print(f"\n{len(results) - failed}/{len(results)} passed")
sys.exit(1 if failed else 0)
