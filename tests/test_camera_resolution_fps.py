#!/usr/bin/env python3
"""Per-camera resolution / frame rate / fit: validation, API save+load, live apply, old cameras.json, ONVIF, diagnostics,
and wide / odd-sized frames (a dragged window) through the real ffmpeg command. Runs on Linux without Chrome."""
import io, json, os, shutil, subprocess, sys, tempfile, threading, time, types, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp = tempfile.mkdtemp(prefix="b2o-res-test-")
os.environ["HOME"] = tmp
sys.path[:0] = [ROOT]
import app_core, camera, netutil, onvif_server, ui_server, platform_win, rtsp_server  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)
def raises(fn, text=""):
    try: fn()
    except ValueError as error: return text in str(error)
    return False

print("== validation helpers")
ok(camera.clean_resolution({}) is None and camera.clean_resolution({"width": "", "height": None}) is None, "no width/height -> None (keep defaults)")
ok(camera.clean_resolution({"width": 1920, "height": 1080}) == (1920, 1080), "1080p")
ok(camera.clean_resolution({"width": "2560", "height": "1080"}) == (2560, 1080), "ultrawide 21:9 (strings accepted)")
ok(camera.clean_resolution({"width": 3440, "height": 1440}) == (3440, 1440), "ultrawide QHD")
ok(camera.clean_resolution({"width": 3840, "height": 2160}) == (3840, 2160), "4K UHD")
ok(camera.clean_resolution({"width": 1281, "height": 721}) == (1280, 720), "odd custom sizes round down to even (yuv420p)")
ok(camera.clean_resolution({"width": 320, "height": 240}) == (320, 240) and camera.clean_resolution({"width": 4096, "height": 2160}) == (4096, 2160), "bounds are inclusive")
ok(raises(lambda: camera.clean_resolution({"width": 319, "height": 720}), "Width") and raises(lambda: camera.clean_resolution({"width": 4098, "height": 720}), "Width"), "width outside 320-4096 rejected")
ok(raises(lambda: camera.clean_resolution({"width": 1280, "height": 239}), "Height") and raises(lambda: camera.clean_resolution({"width": 1280, "height": 2162}), "Height"), "height outside 240-2160 rejected")
ok(raises(lambda: camera.clean_resolution({"width": "abc", "height": 720}), "whole numbers") and raises(lambda: camera.clean_resolution({"width": 1920}), "whole numbers")
   and raises(lambda: camera.clean_resolution({"width": True, "height": 720}), "whole numbers"), "non-numbers / only one side rejected")
ok(camera.clean_fps({}, "webpage") is None and camera.clean_fps({}, "window") == 15, "missing fps: webpage keeps its default, screen gets 15")
ok(camera.clean_fps({"fps": 1}, "webpage") == 1 and camera.clean_fps({"fps": 30}, "webpage") == 30 and camera.clean_fps({"fps": "24"}, "display") == 24, "fps presets accepted")
ok(raises(lambda: camera.clean_fps({"fps": 0.4 if False else 31}, "webpage"), "between 1 and 30") and raises(lambda: camera.clean_fps({"fps": 4}, "window"), "between 5 and 30")
   and raises(lambda: camera.clean_fps({"fps": 60}, "display"), "between 5 and 30") and raises(lambda: camera.clean_fps({"fps": "x"}, "webpage"), "number"), "fps bounds enforced per source type")
ok(camera.clean_fit({}) is None and camera.clean_fit({"fit": "stretch"}) == "stretch" and camera.clean_fit({"fit": "fit"}) == "fit" and raises(lambda: camera.clean_fit({"fit": "zoom"}), "Fit"), "fit: fit / stretch only")

print("== defaults for old cameras.json entries")
legacy = {"id": "11111111-2222-3333-4444-555555555555", "name": "Weather Radar", "url": "https://radar.example", "headless": True}
ok(camera.stream_size(legacy) == (1280, 720) and camera.stream_fps(legacy) == 10 and camera.stream_fit(legacy) == "fit", "webpage without fields = 1280x720 @ 10 fps, fit")
ok(camera.stream_fps({"source_type": "display"}) == 15 and camera.stream_size({"source_type": "display"}) == (1280, 720), "screen source without fields = 1280x720 @ 15 fps")
ok(camera.stream_size({"width": "junk", "height": 5}) == (1280, 720) and camera.stream_size({"width": 99999, "height": 720}) == (1280, 720), "garbage in cameras.json falls back to 1280x720")
ok(camera.stream_size({"width": 1921, "height": 1081}) == (1920, 1080), "hand-edited odd size is made even")
ok(camera.stream_bitrate_kbps(1280, 720) == 2500 and camera.h264_level(1280, 720, 30)[0] == "3.1", "1280x720 keeps 2500k and H.264 level 3.1")
ok(camera.h264_level(1920, 1080, 30)[0] == "4.0" and camera.h264_level(3840, 2160, 30)[0] == "5.1" and camera.h264_level(3440, 1440, 30)[0] == "5.0", "larger streams pick a bigger H.264 level")
ok(camera.stream_bitrate_kbps(1920, 1080) > 2500 and camera.stream_bitrate_kbps(3840, 2160) > camera.stream_bitrate_kbps(1920, 1080) and camera.stream_bitrate_kbps(320, 240) >= 800, "bitrate grows with size")
rt_old = camera.CameraRuntime(dict(legacy), lambda *_: None)
ok((rt_old.width, rt_old.height, rt_old.fps, rt_old.fit, rt_old.level_name, rt_old.bitrate_kbps) == (1280, 720, 10, "fit", "3.1", 2500), "runtime of an old entry is unchanged")

class FakeProc:
    stdin = stdout = stderr = None
    def poll(self): return None
started = {}
real_popen = camera.subprocess.Popen
camera.pick_encoder = lambda binary: "libx264"
camera.subprocess.Popen = lambda command, **kw: (started.__setitem__("cmd", command), FakeProc())[1]
try:
    rt_old._start_ffmpeg("/fake/ffmpeg")
    cmd = started["cmd"]
    ok("-vf" not in cmd and cmd[cmd.index("-b:v") + 1] == "2500k" and cmd[cmd.index("-bufsize") + 1] == "1000k" and cmd[cmd.index("-level") + 1] == "3.1",
       "old headless webpage: no scaler, 2500k / 1000k buffer / level 3.1 exactly as before")
    big = camera.CameraRuntime({"id": "22222222-0000-0000-0000-000000000001", "name": "B", "source_type": "window", "window_id": 3, "app_name": "A",
                                "width": 1920, "height": 1080, "fps": 30}, lambda *_: None)
    big._start_ffmpeg("/fake/ffmpeg")
    cmd = started["cmd"]
    vf = cmd[cmd.index("-vf") + 1]
    ok(vf.startswith("scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:") and "color=black" in vf, "fit mode letterboxes/pillarboxes to 1920x1080 with black")
    ok(cmd[cmd.index("-framerate") + 1] == "30" and cmd[cmd.index("-g") + 1] == "30" and cmd[cmd.index("-level") + 1] == "4.0" and cmd[cmd.index("-b:v") + 1] == "4600k",
       "1080p30 window camera: 30 fps input, 30-frame GOP, level 4.0, 4600k")
    stretch = camera.CameraRuntime({"id": "22222222-0000-0000-0000-000000000002", "name": "S", "source_type": "display", "display_id": 1,
                                    "width": 2560, "height": 1080, "fit": "stretch"}, lambda *_: None)
    stretch._start_ffmpeg("/fake/ffmpeg")
    ok(started["cmd"][started["cmd"].index("-vf") + 1] == "scale=2560:1080", "stretch mode scales straight to 2560x1080 (no bars)")
    helper = camera.screencap_command("/h", {"source_type": "display", "display_id": 1, "width": 2560, "height": 1080}, 15)
    ok(helper[helper.index("--width") + 1] == "2560" and helper[helper.index("--height") + 1] == "1080", "Mac capture helper is told the camera's size")
    win = platform_win.capture_command("ffmpeg", {"source_type": "display", "display_id": 1}, 20, 1920, 1080, use_ddagrab=False, monitors=[{"left": 0, "top": 0, "width": 2560, "height": 1440}], fit="stretch")
    ok("scale=1920:1080,format=yuvj420p" in win and "pad=" not in " ".join(win), "Windows capture honours stretch")
    ok(platform_win.encoder_args("libx264", 30, "9000k", "5.0")[platform_win.encoder_args("libx264", 30, "9000k", "5.0").index("-bufsize") + 1] == "3600k", "Windows encoder args scale the buffer with the bitrate")
    ok(platform_win.encoder_args("h264_nvenc", 15)[platform_win.encoder_args("h264_nvenc", 15).index("-bufsize") + 1] == "1000k", "...and keep 1000k at the default")
finally:
    camera.subprocess.Popen = real_popen
rtsp = rtsp_server.RtspServer(0, "127.0.0.1", lambda *_: None)
ok("profile-level-id=42e01f" in rtsp._sdp(), "RTSP SDP keeps level 3.1 by default")
rtsp.level_idc = big.level_idc
ok("profile-level-id=42e028" in rtsp._sdp(), "RTSP SDP advertises level 4.0 for a 1080p camera")

print("== ONVIF advertises each camera's own size and frame rate")
def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
class Cam:
    def __init__(self, width, height, fps):
        self.name = "C"; self.advertised_ip = "127.0.0.1"; self.fps = fps; self.width = width; self.height = height
        self.onvif_port = free_port(); self.rtsp_port = free_port()
        self.endpoint = "urn:uuid:00000000-0000-0000-0000-000000000009"; self.mac = "02:00:00:00:00:09"; self.serial = "t9"
        self.device_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/device_service"
        self.media_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/media_service"
        self.rtsp_url = f"rtsp://127.0.0.1:{self.rtsp_port}/live"; self.latest_jpeg = b""
def soap(cam, action):
    body = b""
    r = urllib.request.Request(f"http://127.0.0.1:{cam.onvif_port}/onvif/media_service", data=body, method="POST",
                               headers={"Content-Type": f'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/media/wsdl/{action}"'})
    with urllib.request.urlopen(r, timeout=5) as resp: return resp.read().decode()
cams = [Cam(1920, 1080, 30), Cam(3440, 1440, 24)]
servers = [onvif_server.OnvifServer(c, lambda *_: None) for c in cams]
for s in servers: s.start()
time.sleep(0.2)
for c in cams:
    prof = soap(c, "GetProfiles"); enc = soap(c, "GetVideoEncoderConfigurations"); src = soap(c, "GetVideoSources")
    w, h = c.width, c.height
    ok(f"<tt:Width>{w}</tt:Width><tt:Height>{h}</tt:Height>" in prof and f'width="{w}" height="{h}"' in prof and f"<tt:FrameRateLimit>{c.fps}</tt:FrameRateLimit>" in prof, f"GetProfiles reports {w}x{h} @ {c.fps}")
    ok(f"<tt:Width>{w}</tt:Width>" in enc and f"<tt:FrameRateLimit>{c.fps}</tt:FrameRateLimit>" in enc, f"GetVideoEncoderConfigurations reports {w}x{h} @ {c.fps}")
    ok(f"<tt:Framerate>{c.fps}</tt:Framerate>" in src and f"<tt:Height>{h}</tt:Height>" in src, "GetVideoSources reports the same")
    ok("<tt:Max>30</tt:Max>" in soap(c, "GetVideoEncoderConfigurationOptions"), "encoder options allow up to 30 fps")
other = soap(cams[0], "GetProfiles")
ok("3440" not in other and "1280" not in other, "one camera's size never leaks into another's answer")
for s in servers: s.stop()

print("== wide / odd frames are fitted to the exact stream size (real ffmpeg)")
ffmpeg = shutil.which("ffmpeg"); ffprobe = shutil.which("ffprobe")
shots = {}
for size in ("1920x1080", "3000x500", "2800x600", "900x1000", "1001x777", "640x360"):
    out = os.path.join(tmp, size + ".jpg")
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=1", "-frames:v", "1", out], check=True)
    shots[size] = open(out, "rb").read()
def run_ffmpeg(spec, sequence, seconds=4.0):
    rt = camera.CameraRuntime(spec, lambda *_: None)
    camera.pick_encoder = lambda binary: "libx264"
    rt._ffmpeg = rt._start_ffmpeg(ffmpeg)
    out, err = bytearray(), bytearray()
    t1 = threading.Thread(target=lambda: [out.extend(c) for c in iter(lambda: rt._ffmpeg.stdout.read(65536), b"")], daemon=True); t1.start()
    t2 = threading.Thread(target=lambda: [err.extend(c) for c in iter(lambda: rt._ffmpeg.stderr.read(65536), b"")], daemon=True); t2.start()
    end = time.monotonic() + seconds; i = 0
    while time.monotonic() < end:
        rt._write_frame(shots[sequence[(i // 4) % len(sequence)]]); i += 1; time.sleep(0.08)
    started_at = len(out)
    rt._ffmpeg.stdin.close(); time.sleep(0.5); rt._ffmpeg.kill(); t1.join(2); t2.join(2)
    path = os.path.join(tmp, "out.h264"); open(path, "wb").write(bytes(out))
    probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "frame=width,height", "-of", "csv=p=0", path], capture_output=True, text=True)
    sizes = [line.strip(",") for line in probe.stdout.split() if line.strip()]
    decode = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-f", "null", "-"], capture_output=True, text=True)
    return sizes, started_at, bytes(err).decode("utf-8", "replace"), decode.stderr
base = {"id": "33333333-0000-0000-0000-000000000001", "name": "Wide", "source_type": "window", "window_id": 7, "app_name": "A", "fps": 10}
sizes, early, err, derr = run_ffmpeg(dict(base, width=1920, height=1080), ["1920x1080", "3000x500", "2800x600", "900x1000", "1001x777", "640x360"])
ok(len(sizes) > 10 and set(sizes) == {"1920,1080"}, f"fit: {len(sizes)} frames from 6 different window sizes all come out exactly 1920x1080")
ok(early > 0, "video starts flowing while frames are still arriving (no 5 s probe delay)")
ok("No JPEG data" not in err and "Invalid data" not in err and derr.strip() == "", f"no decoder/stride errors when the frame size changes ({(err + derr).strip()[:120]!r})")
sizes, early, err, derr = run_ffmpeg(dict(base, width=1280, height=720, fit="stretch"), ["3000x500", "900x1000", "1920x1080"])
ok(len(sizes) > 10 and set(sizes) == {"1280,720"} and derr.strip() == "", "stretch: ultrawide / tall / 16:9 frames all fill exactly 1280x720")
sizes, early, err, derr = run_ffmpeg(dict(base, width=2560, height=1080), ["1920x1080", "3000x500"])
ok(len(sizes) > 10 and set(sizes) == {"2560,1080"}, "ultrawide camera: output is exactly 2560x1080")

print("== visible Chrome window follows the user's resizing (no grey, no restart)")
class FakeCdp:
    def __init__(self): self.sent = []; self.n = 0
    def send(self, method, params=None): self.n += 1; self.sent.append((method, params)); return self.n
vis = camera.CameraRuntime({"id": "44444444-0000-0000-0000-000000000001", "name": "V", "url": "https://x.example", "width": 1920, "height": 1080}, lambda *_: None)
vis._follows_window = True; vis._needs_scale = True; vis._cdp = FakeCdp(); vis._window_delta = (0, 28); vis._window_seen = (1920, 1108)
def bounds(w, h): return {"result": {"bounds": {"width": w, "height": h}}}
vis._handle_window_bounds(bounds(1920, 1108)); ok(not vis._cdp.sent, "unchanged window: nothing happens")
vis._handle_window_bounds(bounds(2800, 700)); ok(not vis._cdp.sent, "first sighting of a new size is only noted (the drag may still be going)")
vis._handle_window_bounds(bounds(2800, 700))
ok(vis._cdp.sent[-1] == ("Emulation.setDeviceMetricsOverride", {"width": 2800, "height": 672, "deviceScaleFactor": 1, "mobile": False}) and vis._viewport == (2800, 672),
   "second matching poll: page is laid out at the new window size minus the title bar")
vis._handle_window_bounds(bounds(100, 100)); vis._handle_window_bounds(bounds(100, 100))
ok(vis._viewport == (320, 240), "a tiny window is clamped to 320x240")
vis._viewport = (2800, 672); vis._cdp.sent.clear()
vis._check_viewport((2800, 672)); vis._check_viewport((1920, 1080)); vis._check_viewport((1920, 1080)); ok(not vis._cdp.sent, "a couple of stale frames are tolerated")
vis._check_viewport((1920, 1080)); ok(vis._cdp.sent and vis._cdp.sent[-1][1]["width"] == 2800, "Chrome dropping the emulated viewport is re-applied")
ok(vis.width == 1920 and vis.height == 1080 and vis._needs_scale, "the stream size itself never changes")
hl = camera.CameraRuntime({"id": "44444444-0000-0000-0000-000000000002", "name": "H", "url": "https://x.example", "headless": True, "width": 1920, "height": 1080}, lambda *_: None)
ok(not hl._follows_window and not hl._needs_scale, "headless / Docker webpages keep a fixed viewport and need no scaler")

print("== API: save / load / live apply")
class FakeRuntime:
    instances = []
    def __init__(self, spec, log):
        self.spec, self.log = spec, log; self.state = "stopped"; self.detail = ""; self.advertised_ip = ""
        self.onvif_port = self.rtsp_port = self.cdp_port = 0; self.device_xaddr = self.rtsp_url = ""
        self.latest_jpeg = b""; self.frames = 0; self.owns_alias = False; self.alias_iface = ""; self.applied = []
        FakeRuntime.instances.append(self)
    def apply_spec(self, spec): self.spec = spec; self.applied.append(dict(spec))
    def start(self, discovery, ip, owns, iface):
        self.advertised_ip, self.owns_alias, self.alias_iface = ip, owns, iface
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"; self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"
        self.state = "running"; self.latest_jpeg = b"\xff\xd8x\xff\xd9"; self.frames = 1
    def stop(self, discovery, release_alias=True):
        self.state = "stopped"
        if not release_alias: self.owns_alias = False
camera.CameraRuntime = FakeRuntime
netutil.primary_interface = lambda: ("en0", "192.168.1.10")
netutil.reusable_addresses = lambda iface, ip, n: ["192.168.1.200", "192.168.1.201", "192.168.1.202"][:n]
netutil.remove_aliases = lambda iface, ips: (True, "")
# an old cameras.json (no width/height/fps/fit anywhere)
os.makedirs(os.path.dirname(app_core.config_path()), exist_ok=True)
json.dump({"cameras": [dict(legacy)], "start_on_open": False, "open_at_login": False}, open(app_core.config_path(), "w"))
ctl = ui_server.Controller()
httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok", httpd
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
def req(method, path, body=None):
    r = urllib.request.Request(base_url + path, method=method, data=None if body is None else json.dumps(body).encode())
    r.add_header("X-Auth-Token", "tok")
    if body is not None: r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp: return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"null")
def state(cid): return next(c for c in req("GET", "/api/state")[1]["cameras"] if c["id"] == cid)
c0 = state(legacy["id"])
ok((c0["width"], c0["height"], c0["fps"], c0["fit"], c0["resolution"]) == (1280, 720, 10, "fit", "1280\u00d7720 @ 10 fps"), "old camera shows 1280x720 @ 10 fps, fit")
s, spec = req("POST", "/api/cameras", {"name": "Ultra", "url": "https://x.example", "width": 2560, "height": 1080, "fps": 24, "fit": "stretch", "headless": True})
ok(s == 201 and (spec["width"], spec["height"], spec["fps"], spec["fit"]) == (2560, 1080, 24, "stretch"), "add webpage camera with ultrawide / 24 fps / stretch")
saved = json.load(open(app_core.config_path()))["cameras"]
ok(any(c["id"] == spec["id"] and c["width"] == 2560 and c["height"] == 1080 and c["fps"] == 24 and c["fit"] == "stretch" for c in saved), "persisted in cameras.json")
ok("width" not in saved[0] and "fps" not in saved[0], "the old entry was not rewritten with new fields")
s, odd = req("POST", "/api/cameras", {"name": "Odd", "url": "https://x.example", "width": 1281, "height": 721})
ok(s == 201 and (odd["width"], odd["height"]) == (1280, 720) and "fps" not in odd and "fit" not in odd, "odd sizes rounded to even; unset fps/fit are not written")
for bad, label in (({"width": 100, "height": 720}, "too narrow"), ({"width": 1280, "height": 5000}, "too tall"), ({"width": 1280}, "width only"),
                   ({"width": 1280, "height": 720, "fps": 99}, "fps 99"), ({"width": 1280, "height": 720, "fps": 0.5}, "fps 0.5"), ({"width": 1280, "height": 720, "fit": "zoom"}, "bad fit")):
    s, b = req("POST", "/api/cameras", dict({"name": "Bad", "url": "https://x.example"}, **bad))
    ok(s == 400 and b.get("error"), f"rejected: {label}")
s, b = req("POST", "/api/cameras", {"source_type": "display", "name": "D", "display_id": 1, "width": 3840, "height": 2160, "fps": 30, "fit": "fit"})
ok(s == 201 and (b["width"], b["height"], b["fps"]) == (3840, 2160, 30), "display camera: 4K at 30 fps")
disp_id = b["id"]
s, b = req("POST", "/api/cameras", {"source_type": "window", "name": "W", "window_id": 5, "app_name": "Safari", "fps": 4})
ok(s == 400, "screen sources still need at least 5 fps")
ok(req("POST", f"/api/cameras/{spec['id']}/start")[0] == 200, "start the ultrawide camera"); time.sleep(0.6)
rt = ctl.runtimes[spec["id"]]
ok(rt.state == "running", "running")
s, b = req("PUT", f"/api/cameras/{spec['id']}", {"name": "Ultra", "url": "https://x.example", "width": 1920, "height": 1080, "fps": 30, "fit": "fit", "headless": True})
ok(s == 200 and (b["width"], b["height"], b["fps"]) == (1920, 1080, 30), "resolution / fps / fit can be edited while the camera runs")
time.sleep(0.8)
ok(rt.applied and rt.applied[-1]["width"] == 1920 and rt.applied[-1]["fps"] == 30 and rt.state == "running", "...the same runtime is restarted with the new settings")
ok(any("Restarting Ultra" in l for l in ctl.logs), "restart logged")
s, b = req("PUT", f"/api/cameras/{spec['id']}", {"name": "Renamed", "url": "https://x.example", "width": 1920, "height": 1080, "fps": 30, "headless": True})
ok(s == 409 and "Stop this camera" in b["error"], "changing the name of a running camera is still refused")
s, b = req("PUT", f"/api/cameras/{spec['id']}", {"name": "Ultra", "url": "https://y.example", "width": 1920, "height": 1080, "headless": True})
ok(s == 409, "changing the page of a running camera is still refused")
st = state(spec["id"]); ok((st["width"], st["height"], st["fps"], st["fit"]) == (1920, 1080, 30, "fit") and st["resolution"] == "1920\u00d71080 @ 30 fps", "camera card state shows 1920x1080 @ 30 fps")
st = state(disp_id); ok(st["resolution"] == "3840\u00d72160 @ 30 fps", "display card shows 3840x2160 @ 30 fps")
nvr = ctl.nvr_camera_infos(); info = next(i for i in nvr if i["id"] == spec["id"])
ok((info["width"], info["height"], info["fps"]) == (1920, 1080, 30), "NVR presets (Blue Iris / Frigate) use the camera's own size and fps")
s, diag = req("GET", "/api/diagnostics")
import diagnostics
rows = list(diagnostics._camera_rows(ctl, []).values())
ok(s == 200 and sorted(diag["streams"]) == ["1280x720 @ 10 fps", "1280x720 @ 10 fps", "1920x1080 @ 30 fps", "3840x2160 @ 30 fps"], f"/api/diagnostics lists each camera's width x height @ fps {diag.get('streams')}")
ok(any(r["stream"] == "1920x1080 @ 30 fps" and r["resolution"] == "1920x1080" and r["fps"] == 30 and r["fit"] == "fit" for r in rows)
   and any(r["stream"] == "3840x2160 @ 30 fps" for r in rows), "the diagnostics export has per-camera resolution / fps / fit")
ctl.stop_many(ctl.cameras())

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
