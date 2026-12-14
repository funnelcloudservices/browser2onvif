#!/usr/bin/env python3
"""Per-camera crop and zoom for webpage cameras: config validation, DevTools / ffmpeg parameter generation, selector
look-up with fallback to the last region, scheduling (fake clock), the capture loop (fake DevTools), live apply.
Nothing is launched and no network is used."""
import base64, copy, io, os, sys, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-crop-")
sys.path[:0] = [ROOT]
import camera, crop, ui_server  # noqa: E402
from PIL import Image  # noqa: E402

LEGACY = {"id": "04e45a1d-478c-40f5-aed7-f2e8da6d9cda", "name": "AirNav", "url": "https://example.com/", "headless": True,
          "view_only": True, "dedicated_ip": True}
BOX = [320, 180, 640, 360, 1280, 720, 0, 0]   # an element in the middle of a 1280x720 page


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def jpeg(size, color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


class CleanCrop(unittest.TestCase):
    def test_nothing_means_no_crop(self):
        for empty in (None, False, {}, {"enabled": False, "x": 5}):
            self.assertIsNone(crop.clean_crop(empty))
        self.assertIsNone(crop.safe_crop("garbage"))

    def test_rect_normalised(self):
        got = crop.clean_crop({"x": "0.25", "y": 0.1, "w": 0.5, "h": 0.5, "zoom": 1.5, "junk": 1, "enabled": True})
        self.assertEqual(got, {"mode": "rect", "x": 0.25, "y": 0.1, "w": 0.5, "h": 0.5, "zoom": 1.5})
        self.assertEqual(crop.clean_crop({"w": 0.33333333})["w"], 0.3333)
        self.assertEqual(crop.clean_crop({"x": 0.5, "w": 0.50004})["w"], 0.5)   # a hair of float overshoot is clamped

    def test_rejects(self):
        for bad in ([1], "x", {"mode": "css"}, {"x": -0.1}, {"x": 1.5}, {"w": 0}, {"w": 0.005}, {"h": 1.2},
                    {"x": 0.6, "w": 0.6}, {"y": 0.9, "h": 0.5}, {"zoom": 0.5}, {"zoom": 4.5}, {"x": True}, {"x": "left"},
                    {"x": float("nan")}, {"w": float("inf")}, {"zoom": None and 1, "x": []}):
            with self.assertRaises(ValueError, msg=str(bad)):
                crop.clean_crop(bad)

    def test_selector_mode(self):
        got = crop.clean_crop({"mode": "selector", "selector": "  #map canvas.main  ", "zoom": 2})
        self.assertEqual((got["mode"], got["selector"], got["zoom"]), ("selector", "#map canvas.main", 2.0))
        self.assertEqual(crop.region(got), crop.FULL)            # fallback region: the whole page
        for bad in ({"mode": "selector"}, {"mode": "selector", "selector": "  "}, {"mode": "selector", "selector": "a" * 201},
                    {"mode": "selector", "selector": "a\nb"}, {"mode": "selector", "selector": "a\x00"}):
            with self.assertRaises(ValueError):
                crop.clean_crop(bad)
        self.assertNotIn("selector", crop.clean_crop({"mode": "rect", "selector": "#x"}))   # ignored in rect mode

    def test_is_active(self):
        self.assertFalse(crop.is_active(None))
        self.assertFalse(crop.is_active(crop.clean_crop({})) if crop.clean_crop({}) else False)
        self.assertFalse(crop.is_active({"mode": "rect", "x": 0, "y": 0, "w": 1, "h": 1, "zoom": 1.0}))
        self.assertTrue(crop.is_active({"mode": "rect", "x": 0, "y": 0, "w": 1, "h": 1, "zoom": 1.5}))
        self.assertTrue(crop.is_active({"mode": "rect", "x": 0.1, "y": 0, "w": 0.5, "h": 1, "zoom": 1.0}))
        self.assertTrue(crop.is_active({"mode": "selector", "x": 0, "y": 0, "w": 1, "h": 1, "zoom": 1.0, "selector": "#a"}))


class Parameters(unittest.TestCase):
    def test_zoom_one_is_what_the_app_always_sent(self):
        self.assertEqual(crop.viewport_params(1280, 720, 1.0), {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        self.assertEqual(crop.viewport_params(1280, 720, 2.0), {"width": 640, "height": 360, "deviceScaleFactor": 2.0, "mobile": False})
        self.assertEqual(crop.viewport_params(1920, 1080, 1.5)["width"], 1280)

    def test_clip_scales_the_region_up_to_the_stream_size(self):
        clip = crop.clip_params((0.25, 0.25, 0.5, 0.5), (1280, 720), (1280, 720))
        self.assertEqual(clip, {"x": 320.0, "y": 180.0, "width": 640.0, "height": 360.0, "scale": 2.0})
        # Chrome's picture is css * scale * zoom: with zoom 2 the scale halves for the same output size
        clip = crop.clip_params((0.0, 0.0, 0.5, 0.5), (640, 360), (1280, 720), zoom=2.0)
        self.assertEqual((clip["width"], clip["scale"]), (320.0, 2.0))
        self.assertEqual(clip["width"] * clip["scale"] * 2.0, 1280)

    def test_clip_adds_the_scroll_offset(self):
        clip = crop.clip_params((0.5, 0.0, 0.5, 0.5), (1280, 720), (1280, 720), scroll=(10, 1400))
        self.assertEqual((clip["x"], clip["y"]), (650.0, 1400.0))

    def test_scale_is_bounded(self):
        tiny = crop.clip_params((0, 0, 0.01, 0.01), (1280, 720), (4096, 2160))
        self.assertLessEqual(tiny["scale"], crop.MAX_SCALE)
        big = crop.clip_params((0, 0, 1, 1), (1280, 720), (4096, 2160))
        self.assertLessEqual(big["width"] * big["scale"], 4096.001)
        self.assertLessEqual(big["height"] * big["scale"], 2160.001)

    def test_fit_keeps_the_region_and_fill_trims_to_the_stream_aspect(self):
        wide = (0.0, 0.25, 1.0, 0.25)            # 1280 x 180 px: much wider than 16:9
        self.assertEqual(crop.fit_region(wide, (1280, 720), (1280, 720), "fit"), wide)
        self.assertEqual(crop.fit_region(wide, (1280, 720), (1280, 720), "stretch"), wide)
        x, y, w, h = crop.fit_region(wide, (1280, 720), (1280, 720), "fill")
        self.assertAlmostEqual(w * 1280 / (h * 720), 16 / 9, places=3)
        self.assertEqual((y, h), (0.25, 0.25))   # kept in full: only the sides are trimmed
        self.assertAlmostEqual(x + w / 2, 0.5)   # around the centre
        tall = (0.4, 0.0, 0.2, 1.0)
        x, y, w, h = crop.fit_region(tall, (1280, 720), (1280, 720), "fill")
        self.assertAlmostEqual(w * 1280 / (h * 720), 16 / 9, places=3)
        self.assertEqual((x, w), (0.4, 0.2))
        self.assertAlmostEqual(y + h / 2, 0.5)
        for rect in (wide, tall, (0.1, 0.1, 0.3, 0.3)):   # never leaves the page
            x, y, w, h = crop.fit_region(rect, (1280, 720), (1000, 1000), "fill")
            self.assertTrue(-1e-9 <= x and -1e-9 <= y and x + w <= 1 + 1e-9 and y + h <= 1 + 1e-9)

    def test_fill_output_is_exactly_the_stream_size(self):
        view = crop.layout_size(1280, 720, 1.0)
        rect = crop.fit_region((0.1, 0.1, 0.6, 0.3), view, (1280, 720), "fill")
        clip = crop.clip_params(rect, view, (1280, 720))
        self.assertAlmostEqual(clip["width"] * clip["scale"], 1280, delta=1)
        self.assertAlmostEqual(clip["height"] * clip["scale"], 720, delta=1)

    def test_ffmpeg_filters(self):
        self.assertEqual(camera.fit_filter(1280, 720, "stretch"), "scale=1280:720")
        self.assertEqual(camera.fit_filter(1280, 720, "fit"),
                         "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=black")
        self.assertEqual(camera.fit_filter(1280, 720, "fill"),
                         "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720")

    def test_selector_expression_is_quoted_safely(self):
        expr = crop.selector_expression('div[data-x="a\'b"]; alert(1)//')
        self.assertIn('"div[data-x=\\"a\'b\\"]; alert(1)//"', expr)
        self.assertTrue(expr.startswith("(function(){try{") and "getBoundingClientRect" in expr)


class Boxes(unittest.TestCase):
    def test_box_to_fractions(self):
        self.assertEqual(crop.rect_from_box(BOX), (0.25, 0.25, 0.5, 0.5))

    def test_only_the_visible_part_counts(self):
        self.assertEqual(crop.rect_from_box([-100, -50, 740, 400, 1280, 720, 0, 0]), (0.0, 0.0, 0.5, 350 / 720.0 if False else round(350 / 720, 4)))
        self.assertEqual(crop.rect_from_box([1000, 600, 600, 400, 1280, 720])[2:], (round(280 / 1280, 4), round(120 / 720, 4)))

    def test_unusable_boxes(self):
        for bad in (None, [], [1, 2], "x", [0, 0, 1, 1, 1280, 720], [0, 0, 100, 100, 0, 720], [0, 0, 100, 100, 1280, 0],
                    [2000, 0, 100, 100, 1280, 720], [0, 900, 100, 100, 1280, 720], [0, 0, 5, 5, 1280, 3000],
                    [float("nan"), 0, 100, 100, 1280, 720], ["a"] * 8):
            self.assertIsNone(crop.rect_from_box(bad), msg=str(bad))


class Tracker(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.t = crop.CropTracker(self.clock)

    def selector_tracker(self, **extra):
        self.t.configure(dict({"mode": "selector", "selector": "#map", "x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5}, **extra),
                         (1280, 720), "fit")
        return self.t

    def test_inactive_never_looks_or_clips(self):
        self.t.configure(None, (1280, 720), "fit")
        self.assertFalse(self.t.active or self.t.look_due())
        self.assertIsNone(self.t.clip((1280, 720)))

    def test_rect_clip(self):
        self.t.configure({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}, (1280, 720), "fit")
        self.assertEqual(self.t.clip((1280, 720)), {"x": 320.0, "y": 180.0, "width": 640.0, "height": 360.0, "scale": 2.0})
        self.assertEqual(self.t.expression(), crop.SCROLL_EXPRESSION)

    def test_selector_falls_back_to_the_configured_then_the_last_region(self):
        t = self.selector_tracker()
        self.assertEqual(t.current_rect(), (0.1, 0.1, 0.5, 0.5))          # not found yet: configured fallback
        self.assertIn("not found yet", t.status())
        self.assertEqual(t.note_result(BOX), "found")
        self.assertEqual(t.current_rect(), (0.25, 0.25, 0.5, 0.5))
        self.assertEqual(t.status(), "crop: selector found")
        self.assertEqual(t.note_result(None), "missing")                    # element gone (e.g. mid reload)
        self.assertEqual(t.current_rect(), (0.25, 0.25, 0.5, 0.5))          # the last rectangle stays
        self.assertIn("last region", t.status())
        self.assertIsNone(t.note_result(None))                              # still missing: nothing new to log
        self.assertEqual(t.note_result([0, 0, 1, 1, 1280, 720, 0, 0]), None)  # hidden element is "missing" too
        self.assertEqual(t.clip((1280, 720))["x"], 320.0)

    def test_moved_event_and_tolerance(self):
        t = self.selector_tracker()
        t.note_result(BOX)
        self.assertIsNone(t.note_result([321, 180, 640, 360, 1280, 720, 0, 0]))   # < 0.2 %: ignored
        self.assertEqual(t.note_result([100, 100, 640, 360, 1280, 720, 0, 0]), "moved")
        self.assertEqual(t.current_rect()[:2], (round(100 / 1280, 4), round(100 / 720, 4)))

    def test_found_again_after_a_miss(self):
        t = self.selector_tracker()
        t.note_result(BOX)
        t.note_result(None)
        self.assertEqual(t.note_result(BOX), "found")

    def test_scroll_offset_is_followed(self):
        t = self.selector_tracker()
        t.note_result([320, 180, 640, 360, 1280, 720, 0, 1400])
        self.assertEqual(t.clip((1280, 720))["y"], 180.0 + 1400)
        rect = crop.CropTracker(self.clock)
        rect.configure({"x": 0, "y": 0, "w": 0.5, "h": 0.5}, (1280, 720), "fit")
        rect.note_result([1280, 720, 5, 300])
        self.assertEqual((rect.clip((1280, 720))["x"], rect.clip((1280, 720))["y"]), (5.0, 300.0))

    def test_schedule_fast_while_missing_slow_once_found(self):
        t = self.selector_tracker()
        self.assertTrue(t.look_due())                       # right away
        self.assertFalse(t.look_due())
        self.clock.t += 1.9
        self.assertFalse(t.look_due())
        self.clock.t += 0.2
        self.assertTrue(t.look_due())                       # 2 s while not found
        t.note_result(BOX)
        self.clock.t += 2.1
        self.assertFalse(t.look_due())                      # found: the next look is 10 s away
        self.clock.t += 8.0
        self.assertTrue(t.look_due())
        t.note_result(BOX)
        self.clock.t += 9.9
        self.assertFalse(t.look_due())
        self.clock.t += 0.2
        self.assertTrue(t.look_due())

    def test_reload_looks_again_at_once_and_keeps_the_last_region(self):
        t = self.selector_tracker()
        t.look_due(); t.note_result(BOX)
        self.assertFalse(t.look_due())
        t.reload()
        self.assertTrue(t.look_due())
        self.assertEqual(t.current_rect(), (0.25, 0.25, 0.5, 0.5))
        self.assertFalse(t.found)

    def test_garbage_values_never_raise(self):
        t = self.selector_tracker()
        for value in (None, [], "x", [1], {"a": 1}, [None] * 8, ["a", "b", "c", "d", "e", "f", "g", "h"]):
            t.note_result(value)
        self.assertEqual(t.current_rect(), (0.1, 0.1, 0.5, 0.5))

    def test_fill_applies_to_the_selector_region(self):
        t = self.selector_tracker()
        t.configure({"mode": "selector", "selector": "#m"}, (1280, 720), "fill")
        t.note_result([0, 0, 1280, 200, 1280, 720, 0, 0])
        clip = t.clip((1280, 720))
        self.assertAlmostEqual(clip["width"] / clip["height"], 16 / 9, places=2)


class Config(unittest.TestCase):
    def test_only_saved_when_the_form_sends_it(self):
        body = {"name": "A", "url": "https://example.com/"}
        self.assertNotIn("crop", ui_server.Controller.clean_spec(body))
        self.assertNotIn("crop", ui_server.Controller.clean_spec(dict(body, crop=None)))
        self.assertNotIn("crop", ui_server.Controller.clean_spec(dict(body, crop={"enabled": False, "x": 0.2})))
        spec = ui_server.Controller.clean_spec(dict(body, crop={"x": 0.2, "y": 0.2, "w": 0.5, "h": 0.5, "zoom": 2}, fit="fill"))
        self.assertEqual(spec["crop"], {"mode": "rect", "x": 0.2, "y": 0.2, "w": 0.5, "h": 0.5, "zoom": 2.0})
        self.assertEqual(spec["fit"], "fill")

    def test_invalid_is_refused(self):
        with self.assertRaises(ValueError):
            ui_server.Controller.clean_spec({"name": "A", "url": "https://example.com/", "crop": {"w": 3}})
        with self.assertRaises(ValueError):
            ui_server.Controller.clean_spec({"name": "A", "url": "https://example.com/", "fit": "zoomy"})

    def test_fill_is_for_webpages_only(self):
        with self.assertRaises(ValueError):
            ui_server.Controller.clean_screen_spec({"name": "S", "window_id": 4, "app_name": "Safari", "fit": "fill"}, "window")
        spec = ui_server.Controller.clean_screen_spec({"name": "S", "window_id": 4, "app_name": "Safari", "crop": {"w": 0.5}}, "window")
        self.assertNotIn("crop", spec)   # screen sources have no crop

    def test_state_shows_the_saved_crop(self):
        ctl = ui_server.Controller.__new__(ui_server.Controller)
        saved = crop.clean_crop({"x": 0.1, "w": 0.4})
        item = dict(LEGACY, crop=saved)
        self.assertEqual(crop.safe_crop(item.get("crop")), saved)
        self.assertEqual(ui_server.Controller.crop_only_change(item, dict(LEGACY)), True)
        self.assertEqual(ui_server.Controller.crop_only_change(item, dict(LEGACY, name="B")), False)
        self.assertEqual(ui_server.Controller.stream_only_change(item, dict(LEGACY)), True)   # editable while running


class FakeCdp:
    def __init__(self):
        self.sent = []
        self.next = 0

    def send(self, method, params=None):
        self.next += 1
        self.sent.append((self.next, method, params))
        return self.next

    def close(self):
        pass


def make_runtime(**extra):
    spec = copy.deepcopy(LEGACY)
    spec.update(extra)
    logs = []
    rt = camera.CameraRuntime(spec, logs.append)
    rt.state = "running"
    rt.logs = logs
    rt._cdp = FakeCdp()
    return rt


class RuntimeTests(unittest.TestCase):
    def test_old_entry_is_unchanged(self):
        rt = make_runtime()
        self.assertFalse(rt._crop.active or rt._needs_scale)
        self.assertEqual(rt.zoom, 1.0)
        rt._apply_viewport(1280, 720)
        self.assertEqual(rt._cdp.sent[-1][2], {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        self.assertEqual(rt.spec, LEGACY)

    def test_cropped_camera_always_scales_and_zoom_reaches_chrome(self):
        rt = make_runtime(crop=crop.clean_crop({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5, "zoom": 2}))
        self.assertTrue(rt._needs_scale and rt._crop.active)
        rt._apply_viewport(1280, 720)
        self.assertEqual(rt._cdp.sent[-1][2], {"width": 640, "height": 360, "deviceScaleFactor": 2.0, "mobile": False})

    def test_bad_saved_crop_means_no_crop(self):
        rt = make_runtime(crop={"w": 9})
        self.assertFalse(rt._crop.active)

    def test_screen_sources_have_no_crop(self):
        spec = {"id": "11111111-2222-3333-4444-555555555555", "name": "W", "source_type": "window", "window_id": 3,
                "app_name": "X", "url": "", "crop": {"w": 0.5}}
        self.assertFalse(camera.CameraRuntime(spec, lambda m: None)._crop.active)

    def test_ffmpeg_command_has_the_filter(self):
        for fit, want in (("fill", "force_original_aspect_ratio=increase,crop=1280:720"), ("fit", "pad=1280:720"), ("stretch", "scale=1280:720")):
            rt = make_runtime(crop=crop.clean_crop({"w": 0.5, "h": 0.5}), fit=fit)
            with mock.patch.object(camera, "pick_encoder", return_value="libx264"), mock.patch.object(camera.subprocess, "Popen") as popen:
                rt._start_ffmpeg("ffmpeg")
            command = popen.call_args[0][0]
            self.assertIn(want, command[command.index("-vf") + 1])
        plain = make_runtime()
        with mock.patch.object(camera, "pick_encoder", return_value="libx264"), mock.patch.object(camera.subprocess, "Popen") as popen:
            plain._start_ffmpeg("ffmpeg")
        self.assertNotIn("-vf", popen.call_args[0][0])    # no crop, headless: no scaler, exactly as before

    def run_loop(self, rt, frames=3, size=(1280, 720), scripted=None):
        """Run the real _webpage_loop against a scripted DevTools until it has written some frames."""
        written, shots = [], []
        rt._write_frame = lambda payload: (written.append(payload), len(written) >= frames and rt._stop.set())
        rt._stop.clear()
        rt.fps = 30

        def wait(request_ids, timeout):
            for number, method, params in reversed(rt._cdp.sent):
                if number in request_ids and method == "Page.captureScreenshot":
                    shots.append(params)
                    color = (200, 30, 30) if "clip" in params else (30, 30, 200)   # cropped = red, whole page = blue
                    return {"id": number, "result": {"data": base64.b64encode(jpeg(size, color)).decode()}}
            return None

        rt._cdp_wait = wait
        calls = []

        def call(method, params=None, timeout=2):
            calls.append((method, params))
            value = (scripted or {}).get(method)
            return {"id": 1, "result": {"result": {"value": value}}}

        rt._cdp_call = call
        thread = threading.Thread(target=rt._webpage_loop, daemon=True)
        thread.start()
        thread.join(10)
        rt._stop.set()
        self.assertFalse(thread.is_alive())
        return written, shots, calls

    def test_loop_asks_chrome_for_the_clip(self):
        rt = make_runtime(crop=crop.clean_crop({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}))
        written, shots, calls = self.run_loop(rt, size=(1280, 720))
        self.assertEqual(shots[0]["clip"], {"x": 320.0, "y": 180.0, "width": 640.0, "height": 360.0, "scale": 2.0})
        self.assertEqual(rt.latest_jpeg, written[0])

    def test_loop_without_crop_sends_no_clip_and_never_looks_anything_up(self):
        rt = make_runtime()
        written, shots, calls = self.run_loop(rt)
        self.assertTrue(all("clip" not in s for s in shots))
        self.assertEqual(calls, [])

    def test_loop_resolves_the_selector_and_uses_it(self):
        rt = make_runtime(crop=crop.clean_crop({"mode": "selector", "selector": "#map"}))
        written, shots, calls = self.run_loop(rt, scripted={"Runtime.evaluate": BOX})
        self.assertIn("#map", calls[0][1]["expression"])
        self.assertEqual(shots[-1]["clip"]["x"], 320.0)
        self.assertTrue(any("found #map" in line for line in rt.logs))

    def test_loop_keeps_the_last_region_when_the_element_goes_missing(self):
        rt = make_runtime(crop=crop.clean_crop({"mode": "selector", "selector": "#map"}))
        rt._crop.note_result(BOX)
        rt._crop._next_look = 1e12      # no look-up in this run: the element "is missing" from now on
        written, shots, calls = self.run_loop(rt)
        self.assertEqual(shots[-1]["clip"]["x"], 320.0)

    def test_full_page_preview_is_kept_aside(self):
        rt = make_runtime(crop=crop.clean_crop({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}))
        rt._want_full = True
        written, shots, calls = self.run_loop(rt, frames=4)
        self.assertNotIn("clip", shots[0])                       # the one uncropped screenshot ...
        self.assertTrue(rt.full_jpeg and rt.full_jpeg_at > 0)    # ... is stored for the picker
        self.assertTrue(all("clip" in s for s in shots[1:]))     # ... and the stream stays cropped
        self.assertTrue(rt.latest_jpeg != rt.full_jpeg)
        self.assertFalse(rt._want_full)

    def test_request_full_frame_without_crop_is_the_live_frame(self):
        rt = make_runtime()
        rt.raw_jpeg = b"live"
        self.assertEqual(rt.request_full_frame(), b"live")

    def test_request_full_frame_times_out_quietly(self):
        rt = make_runtime(crop=crop.clean_crop({"w": 0.5}))
        self.assertEqual(rt.request_full_frame(wait=0.1), b"")

    def test_frozen_picture_check_samples_the_cropped_frame(self):
        rt = make_runtime(crop=crop.clean_crop({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}), auto_refresh_frozen=True,
                          auto_refresh_frozen_minutes=1)
        seen = []
        rt.watchdog.note_sample = lambda sig, now: seen.append(sig)
        rt.watchdog.want_sample = lambda now: True
        self.run_loop(rt, size=(1280, 720))
        self.assertTrue(seen and seen[0].startswith((b"T", b"H")))

    def test_overlays_are_drawn_on_the_cropped_picture(self):
        rt = make_runtime(crop=crop.clean_crop({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}))
        small = jpeg((640, 360), (10, 200, 10))
        rt.overlays = mock.Mock(active=True)
        rt.overlays.process.side_effect = lambda frame, size: frame
        out = rt._overlay_frame(small)
        rt.overlays.process.assert_called_once_with(small, (1280, 720))   # drawn for the stream's size, on the cropped frame
        self.assertEqual((rt.raw_jpeg, rt.latest_output, out), (small, small, small))

    def test_live_apply_rules(self):
        plain = make_runtime()
        self.assertTrue(plain.can_apply_crop(dict(LEGACY)))               # still no crop: nothing to change
        self.assertFalse(plain.can_apply_crop(dict(LEGACY, crop=crop.clean_crop({"w": 0.5}))))   # frame size would change: restart
        cropped = make_runtime(crop=crop.clean_crop({"w": 0.5}))
        self.assertTrue(cropped.can_apply_crop(dict(LEGACY, crop=crop.clean_crop({"w": 0.25, "zoom": 2}))))
        cropped.apply_crop(dict(LEGACY, crop=crop.clean_crop({"w": 0.25, "zoom": 2})))
        self.assertEqual(cropped.zoom, 2.0)
        self.assertTrue(cropped._viewport_dirty)
        self.assertTrue(any("crop / zoom updated" in line for line in cropped.logs))

    def test_zoom_is_reapplied_by_the_loop(self):
        rt = make_runtime(crop=crop.clean_crop({"zoom": 2}))
        rt._viewport_dirty = True
        self.run_loop(rt, frames=1)
        methods = [m for _, m, _ in rt._cdp.sent]
        self.assertIn("Emulation.setDeviceMetricsOverride", methods)
        self.assertFalse(rt._viewport_dirty)


if __name__ == "__main__":
    unittest.main(verbosity=1)
