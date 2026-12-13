#!/usr/bin/env python3
"""Per-camera Chrome window memory: camera_windows.py + its wiring in camera.py (restore on open, save on move/resize, flush on stop).

First drafts of the unit cases came from aiserver (qwen2.5-coder:14b); reviewed and rewritten. No network, no real osascript.
"""
import json, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT]
import camera, camera_windows, window_state  # noqa: E402
from camera_windows import CameraWindowMemory, camera_key, parse_screens_json  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

def fresh():
    return tempfile.mkdtemp(prefix="b2o-camwin-")

def nb(left, top, width, height, state="normal"):
    return {"left": left, "top": top, "width": width, "height": height, "windowState": state}

def stored(folder, camera_id):
    return window_state.load(folder, camera_key(camera_id), file_name=camera_windows.FILE_NAME)

ID1, ID2 = "04e45a1d-478c-40f5-aed7-f2e8da6d9cda", "f93004c7-134c-40c6-9ae8-2dd7557998ae"
ONE = [(0, 0, 1440, 2530)]
TWO = [(0, 0, 1440, 2530), (1440, 0, 4000, 1400)]
LEFT = [(-1920, 0, 0, 1050), (0, 0, 1440, 2530)]

print("== camera_key / parse_screens_json")
ok(camera_key(ID1) == "camera:" + ID1, "camera_key: uuid ok")
ok(all(camera_key(bad) is None for bad in ("../x", "a/b", "", None, 7, "a" * 65, "x y")), "camera_key: unsafe ids rejected")
ok(camera_key("a" * 64) == "camera:" + "a" * 64, "camera_key: 64 chars ok")
ok(parse_screens_json('[{"x":0,"y":0,"w":1440,"h":2530},{"x":-1920,"y":-30,"w":1920,"h":1050}]') == [(0, 0, 1440, 2530), (-1920, -30, 0, 1020)], "parse_screens_json: negative origins kept")
ok(parse_screens_json("garbage") == [] and parse_screens_json("{}") == [] and parse_screens_json(None) == [], "parse_screens_json: garbage -> []")
ok(parse_screens_json('[1,"a",{"x":0,"y":0,"w":0,"h":5},{"x":0,"y":0,"w":-3,"h":5},{"x":"0","y":0,"w":5,"h":5},{"x":0,"y":0,"w":5}]') == [], "parse_screens_json: bad entries skipped")
ok(isinstance(camera_windows.screen_work_areas(), list), "screen_work_areas never raises")

print("== restore")
d = fresh()
m = CameraWindowMemory(d, ID1, monitors=lambda: ONE)
ok(m.restore_bounds(0, 28) is None, "nothing saved -> None (first run keeps the default size)")
window_state.save(d, {"x": 4, "y": 1666, "width": 1436, "height": 887}, False, camera_key(ID1), file_name=camera_windows.FILE_NAME)
b = m.restore_bounds(0, 28)
ok(b == {"windowState": "normal", "left": 4, "top": 1666, "width": 1436, "height": 887}, "saved frame restored exactly: %s" % b)
window_state.save(d, {"x": 5000, "y": 4000, "width": 900, "height": 700}, False, camera_key(ID2), file_name=camera_windows.FILE_NAME)
b = CameraWindowMemory(d, ID2, monitors=lambda: ONE).restore_bounds(0, 28)
ok(0 <= b["left"] and b["left"] + b["width"] <= 1440 and 0 <= b["top"] and b["top"] + b["height"] <= 2530, "frame on an unplugged screen -> centered on the primary: %s" % b)
window_state.save(d, {"x": 1700, "y": 100, "width": 900, "height": 700}, False, camera_key(ID2), file_name=camera_windows.FILE_NAME)
ok(CameraWindowMemory(d, ID2, monitors=lambda: TWO).restore_bounds(0, 28)["left"] == 1700, "frame on the second screen kept when it is connected")
ok(CameraWindowMemory(d, ID2, monitors=lambda: ONE).restore_bounds(0, 28)["left"] != 1700, "...and moved onto the primary when it is not")
window_state.save(d, {"x": -1500, "y": 50, "width": 900, "height": 700}, False, camera_key(ID2), file_name=camera_windows.FILE_NAME)
ok(CameraWindowMemory(d, ID2, monitors=lambda: LEFT).restore_bounds(0, 28)["left"] == -1500, "negative-x screen to the left is kept")
window_state.save(d, {"x": 10, "y": 10, "width": 40, "height": 30}, False, camera_key(ID2), file_name=camera_windows.FILE_NAME)
b = CameraWindowMemory(d, ID2, monitors=lambda: ONE).restore_bounds(0, 28)
ok(b["width"] >= 320 and b["height"] >= 240 + 28, "tiny saved size raised to the minimum viewport + window chrome: %s" % b)
def boom(): raise RuntimeError("no screens")
ok(CameraWindowMemory(d, ID2, monitors=boom).restore_bounds(0, 28) is not None, "screen lookup failing still restores")
ok(CameraWindowMemory(d, "../evil").restore_bounds() is None, "unsafe id: no restore")

print("== save on move / resize (debounced), flush on stop")
d = fresh(); logs = []
m = CameraWindowMemory(d, ID1, monitors=lambda: ONE, log=logs.append)
m.observe(nb(100, 100, 800, 600)); ok(stored(d, ID1) == {}, "first sighting is not written (a drag may be going)")
m.observe(nb(120, 110, 810, 600)); m.observe(nb(140, 120, 820, 600)); ok(stored(d, ID1) == {}, "a drag in progress writes nothing")
m.observe(nb(140, 120, 820, 600))
ok(stored(d, ID1) == {"x": 140, "y": 120, "width": 820, "height": 600, "maximized": False}, "written once it held still for two polls")
mtime = os.path.getmtime(os.path.join(d, camera_windows.FILE_NAME))
m.observe(nb(140, 120, 820, 600)); m.observe(nb(140, 120, 820, 600)); ok(os.path.getmtime(os.path.join(d, camera_windows.FILE_NAME)) == mtime, "an unchanged frame is not rewritten")
m.observe(nb(0, 0, 1440, 2500, "maximized")); m.observe(nb(0, 0, 1440, 2500, "maximized")); m.observe(nb(5, 5, 10, 10, "minimized"))
ok(stored(d, ID1)["x"] == 140, "maximized / minimized states are never saved")
m.observe(nb(300, 200, 700, 500)); ok(stored(d, ID1)["x"] == 140, "a new frame is still pending")
m.flush(); ok(stored(d, ID1)["x"] == 300, "flush() (camera stopping / app quitting) writes the pending frame")
m.flush(); ok(stored(d, ID1)["x"] == 300, "flush() with nothing pending is a no-op")
for junk in (None, {}, {"left": "a"}, nb(1, 1, 0, 0), nb(float("nan"), 1, 5, 5), [], 5):
    m.observe(junk)
ok(stored(d, ID1)["x"] == 300 and not logs, "junk bounds are ignored without errors")
m2 = CameraWindowMemory(d, ID2, monitors=lambda: ONE); m2.observe(nb(7, 8, 900, 700)); m2.observe(nb(7, 8, 900, 700))
ok(stored(d, ID1)["x"] == 300 and stored(d, ID2)["x"] == 7, "two cameras keep separate sections")
ok(window_state.load(d, "main") == {} and not os.path.exists(os.path.join(d, "window_state.json")), "window_state.json (main window) is never touched")
st = os.stat(os.path.join(d, camera_windows.FILE_NAME)).st_mode & 0o777
ok(st == 0o600 or os.name == "nt", "camera_windows.json is private (0600)")
with open(os.path.join(d, camera_windows.FILE_NAME), "w") as f: f.write("{not json")
ok(CameraWindowMemory(d, ID1, monitors=lambda: ONE).restore_bounds() is None, "corrupt file -> nothing restored, no crash")
m3 = CameraWindowMemory(d, ID1, monitors=lambda: ONE); m3.observe(nb(1, 2, 400, 300)); m3.observe(nb(1, 2, 400, 300))
ok(stored(d, ID1)["x"] == 1, "a corrupt file is replaced by the next save")
bad = CameraWindowMemory(os.path.join(d, "camera_windows.json", "sub"), ID1, monitors=lambda: ONE, log=logs.append)
bad.observe(nb(1, 2, 400, 300)); bad.observe(nb(1, 2, 400, 300)); bad.observe(nb(2, 3, 400, 300)); bad.observe(nb(2, 3, 400, 300))
ok(len(logs) == 1, "an unwritable folder logs once and never raises")

print("== many cameras fit in the file")
d = fresh()
for i in range(300):
    window_state.save(d, {"x": i, "y": i, "width": 900, "height": 700}, False, "camera:cam-%d" % i, file_name=camera_windows.FILE_NAME)
ok(window_state.load(d, "camera:cam-299", file_name=camera_windows.FILE_NAME).get("x") == 299 and window_state.load(d, "camera:cam-0", file_name=camera_windows.FILE_NAME).get("x") == 0, "300 cameras: nothing lost (file is larger than the 8 KB main-window cap)")

print("== wiring in camera.py")
class FakeCdp:
    def __init__(self): self.sent = []; self.n = 0
    def send(self, method, params=None): self.n += 1; self.sent.append((method, params)); return self.n
    def close(self): pass
src = open(os.path.join(ROOT, "camera.py"), encoding="utf-8").read()
ok("camera_windows.CameraWindowMemory(" in src and "restore_bounds(dx, dy" in src, "_prepare_window restores the saved frame")
ok("memory.observe(bounds)" in src and "memory.flush()" in src, "poll results are observed and the pending frame is flushed on shutdown")
rt = camera.CameraRuntime({"id": ID1, "name": "AirNav", "url": "https://x.example", "width": 1920, "height": 1080}, lambda *_: None)
rt._follows_window = True; rt._needs_scale = True; rt._cdp = FakeCdp(); rt._window_delta = (0, 28); rt._window_seen = (1920, 1108); rt._viewport = (1920, 1080)
d = fresh()
rt._window_memory = CameraWindowMemory(d, ID1, monitors=lambda: ONE)
def reply(*a): return {"result": {"bounds": nb(*a)}}
rt._handle_window_bounds(reply(10, 20, 1300, 900)); rt._handle_window_bounds(reply(10, 20, 1300, 900))
ok(stored(d, ID1).get("width") == 1300 and rt._viewport == (1300, 872), "a dragged window is saved and the viewport still follows it")
rt._window_memory.observe(nb(40, 60, 1000, 800)); rt._shutdown_processes()
ok(stored(d, ID1).get("x") == 40, "_shutdown_processes() flushes the last position before Chrome is killed")
rt2 = camera.CameraRuntime({"id": ID2, "name": "N", "url": "https://x.example", "width": 1920, "height": 1080}, lambda *_: None)
rt2._follows_window = True; rt2._cdp = FakeCdp(); rt2._window_delta = (0, 28); rt2._window_seen = (1920, 1108)
rt2._handle_window_bounds({"result": {"bounds": {"width": 1920, "height": 1108}}}); ok(not rt2._cdp.sent, "a runtime without window memory still works (bounds with no left/top)")

passed, total = sum(results), len(results)
print("\n%d/%d passed" % (passed, total))
sys.exit(0 if passed == total else 1)
