import shutil
import subprocess
import types
#!/usr/bin/env python3
"""Camera overlay tests: rendering, compositing, placement, caching, asset upload API and config persistence.

Runs anywhere with Pillow installed (no Mac, no Docker, no cameras):

    python3 tests/test_overlays.py        # or: python3 -m unittest -v tests/test_overlays.py
"""
import base64, http.client, io, json, os, re, subprocess, sys, tempfile, threading, time, unittest, zipfile
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-ov-")
os.environ["HOME"] = TMP
for _name in [k for k in os.environ if k.startswith("B2O_")]:
    del os.environ[_name]
sys.path.insert(0, ROOT)

from PIL import Image, ImageDraw  # noqa: E402
import app_core, camera, overlays, ui_server  # noqa: E402

NOW = time.struct_time((2026, 12, 13, 21, 5, 9, 6, 347, 0))       # Sun Dec 13 2026, 9:05:09 PM
NOW_NEXT_SECOND = time.struct_time((2026, 12, 13, 21, 5, 10, 6, 347, 0))
NOW_NEXT_MINUTE = time.struct_time((2026, 12, 13, 21, 6, 0, 6, 347, 0))


def jpeg(size=(1280, 720), color=(40, 40, 40)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


def png_bytes(size=(200, 100), color=(255, 0, 0, 255), fmt="PNG"):
    picture = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(picture).rectangle((0, 0, size[0] - 1, size[1] - 1), fill=color)
    buffer = io.BytesIO()
    picture.save(buffer, fmt)
    return buffer.getvalue()


def decode(data):
    return Image.open(io.BytesIO(data)).convert("RGB")


def region_changed(before, after, box, threshold=30):
    """How many pixels in box differ noticeably."""
    count = 0
    a, b = before.crop(box).tobytes(), after.crop(box).tobytes()
    for i in range(0, len(a), 3):
        if abs(a[i] - b[i]) + abs(a[i + 1] - b[i + 1]) + abs(a[i + 2] - b[i + 2]) > threshold:
            count += 1
    return count


class TextTests(unittest.TestCase):
    def text(self, **kw):
        return overlays.overlay_text(overlays.normalize_overlay(kw), NOW)

    def test_formats(self):
        self.assertEqual(self.text(type="clock"), "9:05 PM")
        self.assertEqual(self.text(type="clock", show_seconds=True), "9:05:09 PM")
        self.assertEqual(self.text(type="clock", time_format="24h"), "21:05")
        self.assertEqual(self.text(type="date"), "Dec 13, 2026")
        self.assertEqual(self.text(type="date", date_format="numeric"), "12/13/2026")
        self.assertEqual(self.text(type="date", date_format="iso"), "2026-12-13")
        self.assertEqual(self.text(type="date", date_format="weekday"), "Sun, Dec 13")
        self.assertEqual(self.text(type="datetime", time_format="24h"), "Dec 13, 2026  21:05")
        midnight = time.struct_time((2026, 1, 2, 0, 7, 0, 4, 2, 0))
        self.assertEqual(overlays.overlay_text(overlays.normalize_overlay({"type": "clock"}), midnight), "12:07 AM")


class NormalizeTests(unittest.TestCase):
    def test_defaults_and_clamping(self):
        o = overlays.normalize_overlay({"type": "clock", "opacity": 250, "size": 9999, "offset_x": -99999,
                                        "text_color": "red", "position": "nowhere", "evil": "x"})
        self.assertEqual(o["opacity"], 1.0)
        self.assertEqual(o["size"], overlays.TEXT_SIZE[1])
        self.assertEqual(o["offset_x"], -overlays.OFFSET_LIMIT)
        self.assertEqual(o["text_color"], "#FFFFFF")
        self.assertEqual(o["position"], "bottom-right")
        self.assertNotIn("evil", o)
        self.assertEqual(overlays.normalize_overlay({"type": "clock", "opacity": 50})["opacity"], 0.5)
        self.assertEqual(overlays.normalize_overlay({"type": "clock", "opacity": 0})["opacity"], overlays.OPACITY_MIN)
        self.assertEqual(overlays.normalize_overlay({"type": "clock", "opacity": "nan"})["opacity"], 1.0)
        img = overlays.normalize_overlay({"type": "image", "size": 1, "asset": "../../etc/passwd"})
        self.assertEqual(img["size"], overlays.IMAGE_SIZE[0])
        self.assertEqual(img["asset"], "")
        self.assertEqual(overlays.normalize_overlays("garbage"), [])
        self.assertEqual(len(overlays.normalize_overlays([{"type": "clock"}] * 20)), overlays.MAX_OVERLAYS)
        ids = [o["id"] for o in overlays.normalize_overlays([{"type": "clock", "id": "a"}, {"type": "date", "id": "a"}])]
        self.assertEqual(len(set(ids)), 2)

    def test_clean_overlays_strict(self):
        with self.assertRaises(ValueError):
            overlays.clean_overlays([{"type": "video"}], TMP)
        with self.assertRaises(ValueError):
            overlays.clean_overlays([{"type": "clock", "position": "upside"}], TMP)
        with self.assertRaises(ValueError):
            overlays.clean_overlays([{"type": "image"}], TMP)
        with self.assertRaises(ValueError):
            overlays.clean_overlays([{"type": "image", "asset": "missing-abc123.png"}], TMP)
        with self.assertRaises(ValueError):
            overlays.clean_overlays([{"type": "clock"}] * (overlays.MAX_OVERLAYS + 1), TMP)
        with self.assertRaises(ValueError):
            overlays.clean_overlays({"type": "clock"}, TMP)
        self.assertEqual(overlays.clean_overlays(None, TMP), [])
        self.assertEqual(overlays.clean_overlays([{"type": "clock"}], TMP)[0]["type"], "clock")


class PlacementTests(unittest.TestCase):
    def test_nine_positions(self):
        frame, layer = (1000, 500), (100, 50)
        expect = {"top-left": (10, 20), "top-center": (460, 20), "top-right": (890, 20),
                  "middle-left": (10, 245), "center": (460, 245), "middle-right": (890, 245),
                  "bottom-left": (10, 430), "bottom-center": (460, 430), "bottom-right": (890, 430)}
        for position, xy in expect.items():
            self.assertEqual(overlays.place(position, layer, frame, 10, 20), xy, position)

    def test_clamped_inside_frame(self):
        for position in overlays.POSITIONS:
            for off in (-5000, -1, 0, 5000):
                x, y = overlays.place(position, (100, 50), (320, 180), off, off)
                self.assertTrue(0 <= x <= 220 and 0 <= y <= 130, (position, off, x, y))
        self.assertEqual(overlays.place("bottom-right", (500, 500), (100, 100), 10, 10), (0, 0))


class TabularDigitTests(unittest.TestCase):
    """Digits render on a fixed advance, so a ticking clock never changes width or nudges AM/PM."""
    TIMES = ("3:51:11 PM", "3:58:08 PM", "3:00:00 PM", "3:47:52 PM", "3:11:11 PM", "3:44:44 PM")

    def test_width_constant_across_digits(self):
        for kind in ({"type": "clock", "show_seconds": True},
                     {"type": "clock", "show_seconds": True, "bg_pill": False},
                     {"type": "date", "date_format": "numeric"}):
            ov = overlays.normalize_overlay(dict(kind, size=32))
            texts = self.TIMES if kind["type"] == "clock" else ("11/11/2026", "12/08/2026", "10/30/2020")
            sizes = {overlays.render_text_layer(ov, t, 1.0).size for t in texts}
            self.assertEqual(len(sizes), 1, (kind, sizes))

    def test_layout_tabular_with_proportional_font(self):
        # The box's fallback fonts (DejaVu) already have equal-width digits, so check the layout against a font
        # whose digits really differ in width, like SF / Helvetica / Segoe UI on the Mac and Windows.
        widths = dict(zip("0123456789", (10, 5, 9, 9, 10, 9, 9, 8, 9, 9)), **{":": 4, " ": 4, "P": 11, "M": 13})

        class Proportional:
            def getlength(self, s):
                return float(sum(widths[c] for c in s))

        font = Proportional()
        layouts = [overlays._tabular_runs(t, font) for t in self.TIMES]
        self.assertEqual(len({total for _, total in layouts}), 1)
        self.assertEqual(len({runs[-1] for runs, _ in layouts}), 1)          # " PM" run at the same x
        runs, _ = overlays._tabular_runs("1:11", font)
        self.assertEqual(runs[0], (2.5, "1"))                                   # narrow digit centered in its cell

    def test_am_pm_pixels_fixed(self):
        ov = overlays.normalize_overlay({"type": "clock", "show_seconds": True, "size": 32, "bg_pill": False})
        font = overlays._font(32)
        pm = int(font.getlength("PM")) - 2
        crops = set()
        for t in self.TIMES:
            layer = overlays.render_text_layer(ov, t, 1.0)
            w, h = layer.size
            crops.add(layer.crop((w - pm - 3, 0, w, h)).tobytes())
        self.assertEqual(len(crops), 1)

    def test_digits_still_drawn(self):
        ov = overlays.normalize_overlay({"type": "clock", "size": 32})
        a = overlays.render_text_layer(ov, "3:51 PM", 1.0)
        b = overlays.render_text_layer(ov, "3:58 PM", 1.0)
        self.assertEqual(a.size, b.size)
        self.assertNotEqual(a.tobytes(), b.tobytes())


class CompositeTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=TMP)

    def test_clock_draws_in_expected_corner(self):
        comp = overlays.OverlayCompositor([{"type": "clock", "position": "bottom-right", "size": 40}], base_dir=self.base)
        source = jpeg()
        out = comp.process(source, now=NOW)
        before, after = decode(source), decode(out)
        self.assertEqual(after.size, (1280, 720))
        self.assertGreater(region_changed(before, after, (900, 600, 1280, 720)), 200)
        self.assertEqual(region_changed(before, after, (0, 0, 400, 300)), 0)

    def test_every_position_and_tiny_and_huge_frames(self):
        for size in ((64, 36), (320, 180), (1280, 720), (3840, 2160)):
            for position in overlays.POSITIONS:
                comp = overlays.OverlayCompositor([{"type": "datetime", "position": position, "size": 120,
                                                    "offset_x": 900, "offset_y": -900}], base_dir=self.base)
                out = comp.process(jpeg(size), now=NOW)
                self.assertEqual(decode(out).size, size)

    def test_image_overlay_and_opacity(self):
        name = overlays.save_asset("logo.png", png_bytes((200, 100), (255, 0, 0, 255)), self.base)["name"]
        source = jpeg(color=(0, 0, 0))
        full = decode(overlays.OverlayCompositor([{"type": "image", "asset": name, "position": "top-left", "size": 20,
                                                   "offset_x": 0, "offset_y": 0, "opacity": 100}],
                                                 base_dir=self.base).process(source, now=NOW))
        half = decode(overlays.OverlayCompositor([{"type": "image", "asset": name, "position": "top-left", "size": 20,
                                                   "offset_x": 0, "offset_y": 0, "opacity": 50}],
                                                 base_dir=self.base).process(source, now=NOW))
        r_full, r_half = full.getpixel((100, 50))[0], half.getpixel((100, 50))[0]
        self.assertGreater(r_full, 230)
        self.assertTrue(100 < r_half < 160, r_half)
        # 20% of 1280 = 256 px wide, 2:1 aspect -> 128 tall; outside stays black
        self.assertLess(full.getpixel((300, 50))[0], 20)
        self.assertLess(full.getpixel((100, 160))[0], 20)

    def test_transparent_image_pixels_leave_frame_alone(self):
        clear = overlays.save_asset("clear.png", png_bytes((100, 100), (255, 255, 255, 0)), self.base)["name"]
        source = jpeg(color=(10, 80, 10))
        out = overlays.OverlayCompositor([{"type": "image", "asset": clear, "size": 30}], base_dir=self.base).process(source, now=NOW)
        self.assertEqual(region_changed(decode(source), decode(out), (0, 0, 1280, 720)), 0)

    def test_disabled_overlays_and_missing_assets(self):
        source = jpeg()
        comp = overlays.OverlayCompositor([{"type": "clock", "enabled": False}], base_dir=self.base)
        self.assertFalse(comp.active)
        self.assertIs(comp.process(source), source)
        comp = overlays.OverlayCompositor([{"type": "image", "asset": "gone-abcdef.png"}], base_dir=self.base)
        self.assertEqual(decode(comp.process(source, now=NOW)).size, (1280, 720))

    def test_letterbox_to_stream_size(self):
        comp = overlays.OverlayCompositor([{"type": "clock"}], base_dir=self.base)
        out = comp.process(jpeg((1920, 1200), (200, 200, 200)), target_size=(1280, 720), now=NOW)
        frame = decode(out)
        self.assertEqual(frame.size, (1280, 720))
        self.assertLess(sum(frame.getpixel((5, 360))), 30)   # pillarbox bars are black

    def test_cache_reuses_bitmaps(self):
        comp = overlays.OverlayCompositor([{"type": "clock"}, {"type": "date", "position": "top-left"}], base_dir=self.base)
        source = jpeg()
        comp.process(source, now=NOW)
        self.assertEqual(comp.renders, 2)
        comp.process(jpeg(color=(41, 41, 41)), now=NOW_NEXT_SECOND)   # same minute: no re-render
        self.assertEqual(comp.renders, 2)
        comp.process(source, now=NOW_NEXT_MINUTE)                       # clock text changed: one re-render
        self.assertEqual(comp.renders, 3)
        composites = comp.composites
        again = comp.process(source, now=NOW_NEXT_MINUTE)               # same frame object, same text: cached JPEG
        self.assertEqual(comp.composites, composites)
        self.assertTrue(again)
        seconds = overlays.OverlayCompositor([{"type": "clock", "show_seconds": True}], base_dir=self.base)
        seconds.process(source, now=NOW)
        seconds.process(source, now=NOW_NEXT_SECOND)
        self.assertEqual(seconds.renders, 2)

    def test_image_cache_decodes_once(self):
        name = overlays.save_asset("logo.png", png_bytes(), self.base)["name"]
        comp = overlays.OverlayCompositor([{"type": "image", "asset": name}], base_dir=self.base)
        for i in range(5):
            comp.process(jpeg(color=(i, i, i)), now=NOW)
        self.assertEqual(comp.renders, 1)
        self.assertEqual(comp.composites, 5)

    def test_without_pillow_stream_is_untouched(self):
        saved = overlays.Image
        try:
            overlays.Image = None
            messages = []
            comp = overlays.OverlayCompositor([{"type": "clock"}], base_dir=self.base, log=messages.append)
            self.assertFalse(comp.active)
            self.assertTrue(messages and "Pillow" in messages[0])
            source = jpeg()
            self.assertIs(comp.process(source), source)
        finally:
            overlays.Image = saved

    def test_camera_runtime_hooks(self):
        log = []
        spec = {"id": "12345678-aaaa", "name": "Cam", "url": "https://example.com", "overlays": [{"type": "clock"}]}
        runtime = camera.CameraRuntime(spec, log.append)
        self.assertTrue(runtime.overlays.active)
        source = jpeg()
        out = runtime._overlay_frame(source)
        self.assertNotEqual(out, source)
        self.assertIs(runtime.latest_output, out)
        plain = camera.CameraRuntime({"id": "12345678-bbbb", "name": "Old", "url": "https://example.com"}, log.append)
        self.assertFalse(plain.overlays.active)
        self.assertIs(plain._overlay_frame(source), source)
        runtime.overlays.process = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
        self.assertIs(runtime._overlay_frame(source), source)   # failures never stop the stream
        self.assertFalse(runtime.overlays.active)

    def test_raw_frame_stays_clean(self):
        log = []
        spec = {"id": "12345678-cccc", "name": "Cam", "url": "https://example.com", "overlays": [{"type": "clock"}]}
        runtime = camera.CameraRuntime(spec, log.append)
        self.assertEqual(runtime.raw_jpeg, b"")
        source = jpeg()
        out = runtime._overlay_frame(source)
        self.assertIs(runtime.raw_jpeg, source)          # the Overlays editor gets the un-overlaid picture
        self.assertIs(runtime.latest_output, out)
        self.assertNotEqual(runtime.latest_output, runtime.raw_jpeg)
        plain = camera.CameraRuntime({"id": "12345678-dddd", "name": "Old", "url": "https://example.com"}, log.append)
        plain._overlay_frame(source)
        self.assertIs(plain.raw_jpeg, plain.latest_output)   # no overlays: one shared reference, no extra memory


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=TMP)

    def test_valid_uploads(self):
        for fmt, filename in (("PNG", "My Logo!.png"), ("WEBP", "icon.webp"), ("GIF", "a.gif"), ("JPEG", "b.jpg")):
            data = png_bytes(fmt=fmt) if fmt != "JPEG" else jpeg((64, 64))
            info = overlays.save_asset(filename, data, self.base)
            self.assertTrue(overlays.valid_asset_name(info["name"]), info)
            self.assertTrue(info["name"].endswith(".png"))   # re-encoded clean
            self.assertGreater(info["width"], 0)
        self.assertTrue(overlays.list_assets(self.base)[0]["name"].startswith(("my-logo", "icon", "a-", "b-")))

    def test_rejections(self):
        with self.assertRaises(ValueError):
            overlays.save_asset("x.png", b"not an image at all", self.base)
        with self.assertRaises(ValueError):
            overlays.save_asset("x.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 64, self.base)   # PNG magic, broken body
        with self.assertRaises(ValueError):
            overlays.save_asset("x.png", b"\x89PNG\r\n\x1a\n" + b"\0" * (overlays.ASSET_MAX_BYTES + 1), self.base)
        with self.assertRaises(ValueError):
            overlays.save_asset("x.png", b"", self.base)
        for bad in ("../x.png", "..png", "a/b.png", "a\\b.png", ".hidden.png", "x.exe", "x.png/..", ""):
            self.assertFalse(overlays.valid_asset_name(bad), bad)
            with self.assertRaises(ValueError):
                overlays.asset_path(bad, self.base)
        name = overlays.save_asset("../../evil.png", png_bytes(), self.base)["name"]
        self.assertNotIn("..", name)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "overlays", name)))

    def test_read_and_delete(self):
        name = overlays.save_asset("logo.png", png_bytes(), self.base)["name"]
        data, kind = overlays.read_asset(name, self.base)
        self.assertEqual(kind, "image/png")
        self.assertTrue(data.startswith(b"\x89PNG"))
        overlays.delete_asset(name, self.base)
        with self.assertRaises(LookupError):
            overlays.read_asset(name, self.base)


class ServerTests(unittest.TestCase):
    """The /api/overlays/assets endpoints and camera persistence, through the real request handler."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = ui_server.Controller.__new__(ui_server.Controller)
        cls.ctl.lock = threading.RLock()
        cls.ctl.config_lock = threading.Lock()
        cls.ctl.config = {"cameras": [{"id": "aaaaaaaa-0000", "name": "Legacy", "url": "https://example.com/old",
                                       "headless": False, "view_only": False}]}
        cls.ctl.runtimes = {}
        cls.ctl.logs = []
        cls.ctl.log = cls.ctl.logs.append
        cls.ctl.save = lambda: None
        cls.ctl.closed = False
        cls.ctl.unifi_result = None

        handler_cls = ui_server.Handler

        class TestHandler(handler_cls):
            pass
        TestHandler.controller = cls.ctl
        TestHandler.token = "t" * 32
        TestHandler.remote = False
        TestHandler.password = ""
        TestHandler.port = 0
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, token="t" * 32):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if token:
            headers["X-Auth-Token"] = token
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, response.getheader("Content-Type") or "", data

    def test_auth_required(self):
        for method, path in (("GET", "/api/overlays/assets"), ("GET", "/api/overlays/assets/x-abcdef.png"),
                             ("POST", "/api/overlays/assets"), ("DELETE", "/api/overlays/assets/x-abcdef.png")):
            status, _, _ = self.request(method, path, body={} if method != "GET" else None, token="")
            self.assertEqual(status, 401, (method, path))
            status, _, _ = self.request(method, path, body={} if method != "GET" else None, token="wrong" * 8)
            self.assertEqual(status, 401, (method, path))

    def test_upload_list_serve_use_delete(self):
        data = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
        status, _, raw = self.request("POST", "/api/overlays/assets", {"filename": "Company Logo.png", "data": data})
        self.assertEqual(status, 201, raw)
        name = json.loads(raw)["name"]
        status, _, raw = self.request("GET", "/api/overlays/assets")
        listing = json.loads(raw)
        self.assertTrue(listing["available"])
        self.assertIn(name, [a["name"] for a in listing["assets"]])
        status, kind, raw = self.request("GET", "/api/overlays/assets/" + name)
        self.assertEqual((status, kind), (200, "image/png"))
        self.assertTrue(raw.startswith(b"\x89PNG"))
        # A camera that uses the image ...
        body = {"name": "Radar", "url": "https://example.com/radar",
                "overlays": [{"type": "image", "asset": name, "opacity": 80, "size": 12, "position": "top-left"},
                             {"type": "clock", "position": "bottom-right", "show_seconds": True}]}
        status, _, raw = self.request("POST", "/api/cameras", body)
        self.assertEqual(status, 201, raw)
        spec = json.loads(raw)
        self.assertEqual([o["type"] for o in spec["overlays"]], ["image", "clock"])
        self.assertEqual(spec["overlays"][0]["opacity"], 0.8)
        # ... blocks deleting it
        status, _, raw = self.request("DELETE", "/api/overlays/assets/" + name)
        self.assertEqual(status, 409, raw)
        # edit: drop overlays -> key removed again (old cameras.json shape)
        status, _, raw = self.request("PUT", "/api/cameras/" + spec["id"], {"name": "Radar", "url": "https://example.com/radar", "overlays": []})
        self.assertEqual(status, 200, raw)
        self.assertNotIn("overlays", json.loads(raw))
        status, _, _ = self.request("DELETE", "/api/overlays/assets/" + name)
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/api/overlays/assets/" + name)
        self.assertEqual(status, 404)

    def test_upload_rejections(self):
        bad = [{"filename": "x.png", "data": base64.b64encode(b"hello world, not an image").decode()},
               {"filename": "x.png", "data": "!!!not base64!!!"},
               {"filename": "x.png"},
               {"filename": "x.png", "data": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * (overlays.ASSET_MAX_BYTES + 10)).decode()}]
        for body in bad:
            status, _, raw = self.request("POST", "/api/overlays/assets", body)
            self.assertEqual(status, 400, (status, raw[:200]))
        for path in ("/api/overlays/assets/..%2F..%2Fcameras.json", "/api/overlays/assets/%2E%2E.png",
                     "/api/overlays/assets/x.exe"):
            status, _, _ = self.request("GET", path)
            self.assertIn(status, (400, 404), path)
            status, _, _ = self.request("DELETE", path, {})
            self.assertIn(status, (400, 404), path)

    def test_camera_overlay_validation(self):
        for overlays_value in ([{"type": "video"}], [{"type": "image", "asset": "nope-123456.png"}],
                               [{"type": "clock", "position": "sideways"}], "clock"):
            status, _, raw = self.request("POST", "/api/cameras", {"name": "X", "url": "https://example.com", "overlays": overlays_value})
            self.assertEqual(status, 400, raw)

    def test_legacy_camera_untouched(self):
        state = self.ctl.state()
        legacy = [c for c in state["cameras"] if c["id"] == "aaaaaaaa-0000"][0]
        self.assertEqual(legacy["overlays"], [])
        self.assertNotIn("overlays", self.ctl.config["cameras"][0])
        self.assertIn("available", state["overlays"])
        spec = ui_server.Controller.clean_spec({"name": "A", "url": "https://example.com"})
        self.assertNotIn("overlays", spec)


class RawSnapshotTests(ServerTests):
    """GET /api/cameras/<id>/snapshot?raw=1 serves the clean frame behind the Overlays preview."""

    CAM = "aaaaaaaa-0000"

    def tearDown(self):
        self.ctl.runtimes.pop(self.CAM, None)

    def test_raw_snapshot(self):
        path = "/api/cameras/%s/snapshot?raw=1" % self.CAM
        self.assertEqual(self.request("GET", path, token="")[0], 401)
        self.assertEqual(self.request("GET", path, token="wrong" * 8)[0], 401)
        self.assertEqual(self.request("GET", path)[0], 404)                 # no runtime yet
        self.assertEqual(self.request("GET", "/api/cameras/bbbbbbbb-9999/snapshot?raw=1")[0], 404)
        runtime = types.SimpleNamespace(state="running", raw_jpeg=b"", latest_output=b"", latest_jpeg=b"")
        self.ctl.runtimes[self.CAM] = runtime
        self.assertEqual(self.request("GET", path)[0], 404)                 # running, no frame captured yet
        runtime.raw_jpeg, runtime.latest_output, runtime.latest_jpeg = b"RAW", b"OVL", b"RAW"
        status, ctype, data = self.request("GET", path)
        self.assertEqual((status, ctype, data), (200, "image/jpeg", b"RAW"))
        status, _, data = self.request("GET", "/api/cameras/%s/snapshot" % self.CAM)
        self.assertEqual((status, data), (200, b"OVL"))                     # normal snapshot keeps overlays
        runtime.state = "stopped"
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", "/api/cameras/%s/snapshot" % self.CAM)[0], 204)


class WiringTests(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
            return handle.read()

    def test_builds_ship_overlays(self):
        self.assertRegex(self.read("build_app.sh"), r"(?m)^PY_FILES=\(.*\boverlays\.py\b")
        self.assertIn("BEGIN pillow-bundle", self.read("build_app.sh"))
        self.assertIn('"overlays"', self.read("windows", "build_win.ps1"))
        self.assertIn("pillow", self.read("Dockerfile").lower())
        self.assertIn("tests/test_overlays.py", self.read(".github", "workflows", "build-release.yml"))

    def test_ui_has_overlay_controls(self):
        html, js = self.read("ui", "index.html"), self.read("ui", "app.js")
        for marker in ('id="ovAdd"', 'id="ovPreview"', 'id="ovList"', 'id="ovFile"', 'value="image"'):
            self.assertIn(marker, html)
        for marker in ("/api/overlays/assets", "overlays: overlayBody()", "renderOvPreview", "ovPlace"):
            self.assertIn(marker, js)

    def test_ui_live_frame_preview(self):
        html, js, css = self.read("ui", "index.html"), self.read("ui", "app.js"), self.read("ui", "styles.css")
        for marker in ('id="ovFrame"', 'id="ovFrameRefresh"', 'id="ovFrameHint"', "Start camera to preview live feed"):
            self.assertIn(marker, html)
        for marker in ("&raw=1", "startOvFrame(cam)", "stopOvFrame();", "box.style.aspectRatio", "'fill' : 'contain'"):
            self.assertIn(marker, js)
        close = js[js.index("function closeModal()"):]
        self.assertIn("stopOvFrame()", close[:close.index("\n  }")])          # no refresh timer leaks after close
        self.assertIn(".ov-frame", css)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_app_js_syntax(self):
        result = subprocess.run(["node", "--check", os.path.join(ROOT, "ui", "app.js")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_diagnostics_never_leak_asset_names(self):
        import diagnostics
        summary = overlays.summary([{"type": "image", "asset": "secret-logo-abcdef.png"}, {"type": "clock"}])
        self.assertEqual(summary["count"], 2)
        self.assertNotIn("secret", json.dumps(summary))
        self.assertIn("overlays.summary", self.read("diagnostics.py"))


class MacPillowBundleTests(unittest.TestCase):
    """The macOS app may run on Homebrew Python 3.13 or Apple's /usr/bin/python3 (CLT Python 3.9 on macOS 26/27),
    so the bundled Pillow must carry a compiled module for every CPython it can meet (alpha.5 shipped cp313 only)."""

    def read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
            return handle.read()

    def section(self):
        text = self.read("build_app.sh")
        return text[text.index("# BEGIN pillow-bundle"):text.index("# END pillow-bundle")]

    def test_pins_a_pillow_that_covers_python_39_to_314(self):
        block = self.section()
        self.assertIn('PILLOW_VERSION="$' + '{B2O_PILLOW_VERSION:-11.3.0}"', block)
        self.assertIn("3.9 3.10 3.11 3.12 3.13 3.14", block)
        self.assertNotIn("--abi cp313", block)
        self.assertIn('--abi "$abi"', block)

    def test_main_m_can_fall_back_to_system_python_39(self):
        self.assertIn('@"/usr/bin/python3"', self.read("macos_shell", "main.m"))

    def test_pylib_is_signed_before_the_bundle(self):
        text = self.read("build_app.sh")
        sign_pylib = text.index('find "$STAGE/Contents/Resources/pylib" -type f')
        sign_bundle = text.index('codesign --force --deep --sign - "$STAGE"')
        self.assertLess(sign_pylib, sign_bundle)
        self.assertIn("'*.dylib'", text[sign_pylib:sign_bundle])

    def test_overlays_puts_pylib_first(self):
        self.assertIn("sys.path.insert(0, _PYLIB)", self.read("overlays.py"))

    def merge(self, wheels, dest):
        block = self.section()
        script = block[block.index("<<'PYUNZIP'\n") + len("<<'PYUNZIP'\n"):block.index("\nPYUNZIP\n")]
        return subprocess.run([sys.executable, "-", dest] + wheels, input=script, text=True, capture_output=True)

    def fake_wheel(self, folder, abi, shared=b"# shared\n"):
        path = os.path.join(folder, "pillow-11.3.0-%s-%s-macosx_11_0_arm64.whl" % (abi, abi))
        with zipfile.ZipFile(path, "w") as wheel:
            wheel.writestr("PIL/__init__.py", shared)
            wheel.writestr("PIL/.dylibs/libjpeg.62.4.0.dylib", b"dylib")
            wheel.writestr("PIL/_imaging.cpython-%s-darwin.so" % abi[2:], abi.encode())
            wheel.writestr("pillow-11.3.0.dist-info/WHEEL", ("Tag: %s\n" % abi).encode())
        return path

    def test_wheels_for_every_abi_merge_into_one_pylib(self):
        with tempfile.TemporaryDirectory() as tmp:
            wheels = [self.fake_wheel(tmp, abi) for abi in ("cp39", "cp310", "cp311", "cp312", "cp313", "cp314")]
            dest = os.path.join(tmp, "pylib")
            result = self.merge(wheels, dest)
            self.assertEqual(result.returncode, 0, result.stderr)
            names = sorted(os.listdir(os.path.join(dest, "PIL")))
            for minor in ("39", "310", "311", "312", "313", "314"):
                self.assertIn("_imaging.cpython-%s-darwin.so" % minor, names)
            self.assertTrue(os.path.isfile(os.path.join(dest, "PIL", ".dylibs", "libjpeg.62.4.0.dylib")))

    def test_mixed_pillow_versions_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            wheels = [self.fake_wheel(tmp, "cp39"), self.fake_wheel(tmp, "cp313", shared=b"# other\n")]
            result = self.merge(wheels, os.path.join(tmp, "pylib"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("disagree", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
