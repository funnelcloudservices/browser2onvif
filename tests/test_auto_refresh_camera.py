#!/usr/bin/env python3
"""Auto-refresh wiring in camera.py / ui_server.py: reload ladder, probe, crash events, in-place browser relaunch with
back-off, overlay-independent frozen sampling, the saved-config shape (old cameras.json files load unchanged).

Fakes only: a scripted _cdp_call stands in for Chrome, time.monotonic is a fake clock, nothing is launched."""
import copy, io, json, os, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-autorefresh-")
sys.path[:0] = [ROOT]
import auto_refresh as ar  # noqa: E402
import camera, overlays, ui_server  # noqa: E402

LEGACY = {"id": "04e45a1d-478c-40f5-aed7-f2e8da6d9cda", "name": "Scanner", "url": "https://example.com/", "headless": False,
          "view_only": True, "dedicated_ip": True}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeBrowser:
    """Scripted DevTools: replies per method, in order; None = the page never answers (a timeout)."""
    def __init__(self, script=None):
        self.script, self.calls = dict(script or {}), []

    def __call__(self, method, params=None, timeout=2):
        self.calls.append((method, params, timeout))
        queue = self.script.get(method)
        if queue:
            return queue.pop(0)
        return {"id": 1, "result": {}}


def runtime(spec=None, **extra):
    spec = copy.deepcopy(spec or LEGACY)
    spec.update(extra)
    logs = []
    rt = camera.CameraRuntime(spec, logs.append)
    rt.state = "running"
    rt.logs = logs
    rt._apply_viewport = lambda *a, **k: None
    return rt


class ConfigTests(unittest.TestCase):
    def test_old_entry_gets_defaults_and_is_not_touched(self):
        before = copy.deepcopy(LEGACY)
        rt = runtime()
        self.assertEqual(rt.spec, before)                      # nothing was added to the entry
        self.assertEqual(rt.watchdog.settings, ar.DEFAULTS)    # crash recovery on, frozen / timed off
        self.assertTrue(rt.watchdog.settings["auto_refresh_crash"])
        self.assertFalse(rt.watchdog.settings["auto_refresh_frozen"] or rt.watchdog.settings["auto_refresh_timed"])

    def test_clean_spec_only_stores_keys_the_form_sent(self):
        legacy_body = {"name": "A", "url": "https://example.com/"}
        spec = ui_server.Controller.clean_spec(legacy_body)
        self.assertFalse([k for k in spec if k.startswith("auto_refresh")])
        body = dict(legacy_body, auto_refresh_crash=False, auto_refresh_frozen=True, auto_refresh_frozen_minutes=15,
                    auto_refresh_timed=True, auto_refresh_timed_minutes=90)
        spec = ui_server.Controller.clean_spec(body)
        self.assertEqual({k: spec[k] for k in ar.KEYS}, {"auto_refresh_crash": False, "auto_refresh_frozen": True,
                         "auto_refresh_frozen_minutes": 15, "auto_refresh_timed": True, "auto_refresh_timed_minutes": 90})
        self.assertEqual(ar.settings_from_spec(spec)["auto_refresh_timed_minutes"], 90)

    def test_bad_minutes_are_rejected(self):
        with self.assertRaises(ValueError):
            ui_server.Controller.clean_spec({"name": "A", "url": "https://example.com/", "auto_refresh_frozen_minutes": 0})

    def test_other_keys_survive_and_old_fields_unchanged(self):
        spec = ui_server.Controller.clean_spec(dict(LEGACY, auto_refresh_timed=True, auto_refresh_timed_minutes=30), LEGACY["id"])
        for key, value in LEGACY.items():
            self.assertEqual(spec[key], value)

    def test_live_edit_rules(self):
        old = dict(LEGACY)
        new = dict(LEGACY, auto_refresh_frozen=True, auto_refresh_frozen_minutes=5)
        self.assertTrue(ui_server.Controller.auto_refresh_only_change(old, new))
        self.assertTrue(ui_server.Controller.stream_only_change(old, new))       # allowed on a running camera
        self.assertFalse(ui_server.Controller.auto_refresh_only_change(old, dict(new, fps=15)))
        self.assertFalse(ui_server.Controller.auto_refresh_only_change(old, dict(new, url="https://other.example/")))
        self.assertFalse(ui_server.Controller.stream_only_change(old, dict(new, name="Other")))

    def test_screen_cameras_store_nothing(self):
        self.assertNotIn("auto_refresh_crash", ui_server.Controller.clean_screen_spec(
            {"name": "D", "display_id": 1, "auto_refresh_crash": False}, "display"))

    def test_apply_auto_refresh_in_place_keeps_counts(self):
        rt = runtime()
        rt.watchdog.mark_reloaded("x", 1.0)
        rt.apply_auto_refresh(dict(LEGACY, auto_refresh_timed=True, auto_refresh_timed_minutes=7))
        info = rt.auto_refresh_info()
        self.assertEqual((info["count"], info["auto_refresh_timed"], info["auto_refresh_timed_minutes"], info["supported"]),
                         (1, True, 7, True))
        self.assertFalse(runtime({"id": "x", "name": "D", "source_type": "display", "display_id": 1}).auto_refresh_info()["supported"])


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher = mock.patch.object(camera.time, "monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reload_ladder(self):
        rt = runtime()
        rt._cdp_call = FakeBrowser()
        rt._reload_page()
        self.assertEqual([c[0] for c in rt._cdp_call.calls], ["Page.reload"])
        rt._cdp_call = FakeBrowser({"Page.reload": [None]})                       # reload unanswered -> navigate
        rt._reload_page()
        self.assertEqual([c[0] for c in rt._cdp_call.calls], ["Page.reload", "Page.navigate"])
        self.assertEqual(rt._cdp_call.calls[1][1], {"url": "https://example.com/"})
        rt._cdp_call = FakeBrowser({"Page.reload": [{"error": {}}], "Page.navigate": [None]})
        with self.assertRaises(camera.BrowserGone):                               # nothing answers -> relaunch the browser
            rt._reload_page()

    def test_timed_and_frozen_reloads_are_logged_and_not_backed_off(self):
        rt = runtime()
        rt._cdp_call = FakeBrowser()
        rt._auto_refresh(("timed refresh (every 60 min)", "reload"))
        rt._auto_refresh(("picture frozen for 10 min", "reload"))
        self.assertEqual(rt.watchdog.status()["count"], 2)
        self.assertEqual(rt.watchdog.backoff.attempts, 0)
        self.assertTrue(any("auto-refresh: picture frozen for 10 min" in line for line in rt.logs))
        self.assertGreater(rt.watchdog.status()["last_at"], 0)

    def test_crash_reload_uses_the_backoff(self):
        rt = runtime()
        rt._cdp_call = FakeBrowser()
        rt._auto_refresh((ar.REASON_CRASH, "reload"))
        self.assertEqual(rt.watchdog.backoff.attempts, 1)
        self.assertEqual(rt.watchdog.backoff.next_allowed, self.clock.t + 10)
        self.assertFalse(rt.watchdog.crash_flag)

    def test_probe_that_answers_does_not_reload(self):
        rt = runtime()
        rt._cdp_call = FakeBrowser({"Runtime.evaluate": [{"id": 1, "result": {"result": {"value": 2}}}]})
        rt._auto_refresh((ar.REASON_HUNG, "probe"))
        self.assertEqual([c[0] for c in rt._cdp_call.calls], ["Runtime.evaluate"])
        self.assertEqual(rt.watchdog.status()["count"], 0)

    def test_probe_timeout_reloads_as_not_responding(self):
        rt = runtime()
        rt._cdp_call = FakeBrowser({"Runtime.evaluate": [None]})
        rt._auto_refresh((ar.REASON_HUNG, "probe"))
        self.assertEqual([c[0] for c in rt._cdp_call.calls], ["Runtime.evaluate", "Page.reload"])
        self.assertEqual(rt.watchdog.status()["last_reason"], ar.REASON_HUNG)

    def test_devtools_events(self):
        rt = runtime()
        rt._stop.clear()

        class Sock:
            def __init__(self, messages):
                self.messages = list(messages)
            def recv_json(self):
                return self.messages.pop(0) if self.messages else None
        rt._cdp = Sock([{"method": "Inspector.targetCrashed"}, {"id": 7, "result": {}}])
        self.assertEqual(rt._cdp_wait(7, 5)["id"], 7)
        self.assertTrue(rt.watchdog.crash_flag)
        self.assertTrue(any("renderer crashed" in line for line in rt.logs))
        rt._cdp = Sock([{"method": "Inspector.detached", "params": {"reason": "Render process gone."}}, {"id": 8}])
        rt.watchdog.mark_started(0.0)
        rt._cdp_wait(8, 5)
        self.assertTrue(rt.watchdog.crash_flag)
        rt._cdp = Sock([{"method": "Inspector.detached", "params": {"reason": "target_closed"}}])
        with self.assertRaises(camera.BrowserGone):
            rt._cdp_wait(9, 5)

    def test_frozen_sampling_ignores_overlays(self):
        """The watchdog samples latest_jpeg (the page before overlays), so a clock overlay that ticks every second
        never looks like movement."""
        ok, _reason = overlays.available()
        if not ok:
            self.skipTest("Pillow overlays are not available here")
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (1280, 720), (30, 60, 90)).save(buf, "JPEG")
        page = buf.getvalue()
        rt = runtime(overlays=[{"type": "clock", "show_seconds": True}], auto_refresh_frozen=True)
        rt.latest_jpeg = page
        outputs = set()
        for second in range(0, 600, 3):
            self.clock.t = 1000.0 + second
            shown = overlays.time.localtime(1_700_000_000 + second)
            with mock.patch.object(overlays.time, "localtime", return_value=shown):
                outputs.add(rt._overlay_frame(page))
            rt._watch_frame(self.clock.t)
        self.assertGreater(len(outputs), 1)                          # the overlaid picture really did change every tick
        self.assertEqual(rt.latest_jpeg, page)                       # ... while the sampled frame never did
        self.assertTrue(rt.watchdog.detector.is_frozen(1000.0 + 600))
        self.assertEqual(rt.watchdog.evaluate(1000.0 + 600), ("picture frozen for 10 min", "reload"))


class RecoverTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher = mock.patch.object(camera.time, "monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.rt = runtime()
        self.rt._browser_path = "/fake/chrome"
        self.launches, self.shutdowns = [], []

        def hold(seconds):
            self.clock.t += seconds
        self.rt._hold_last_frame = hold
        self.rt._shutdown_browser = lambda: self.shutdowns.append(self.clock.t)
        self.rt._chrome = object()

    def test_relaunch_backoff_schedule_and_window_reuse(self):
        results = [RuntimeError("no chrome"), RuntimeError("still no"), RuntimeError("nope"), None]

        def launch(path):
            self.launches.append(round(self.clock.t - 1000))
            outcome = results.pop(0)
            if outcome:
                raise outcome
        self.rt._launch_browser = launch
        self.rt._recover_browser("Chrome quit.")
        # first attempt at once, then +10 s, +30 s, +60 s
        self.assertEqual(self.launches, [0, 10, 40, 100])
        self.assertEqual(self.rt.state, "running")                 # restored once the browser is back
        self.assertEqual(self.rt.watchdog.status()["count"], 1)
        self.assertIn("browser relaunched", self.rt.watchdog.status()["last_reason"])
        self.assertGreaterEqual(len(self.shutdowns), 4)

    def test_every_five_minutes_after_the_schedule(self):
        def launch(path):
            self.launches.append(round(self.clock.t - 1000))
            if len(self.launches) < 7:
                raise RuntimeError("down")
        self.rt._launch_browser = launch
        self.rt._recover_browser("x")
        self.assertEqual(self.launches, [0, 10, 40, 100, 400, 700, 1000])

    def test_capture_loop_recovers_only_when_enabled(self):
        calls = []

        def loop():
            calls.append("loop")
            if len(calls) == 1:
                raise camera.BrowserGone("Chrome quit.")
        self.rt._webpage_loop = loop
        self.rt._recover_browser = lambda why: calls.append("recover:" + why)
        self.rt._capture_loop()
        self.assertEqual(calls, ["loop", "recover:Chrome quit.", "loop"])
        calls.clear()
        off = runtime(auto_refresh_crash=False)
        off._browser_path = "/fake/chrome"
        off._webpage_loop = loop
        with self.assertRaises(camera.BrowserGone):                  # old behaviour: the run loop restarts the capture
            off._capture_loop()

    def test_stop_ends_recovery(self):
        self.rt._launch_browser = lambda path: (_ for _ in ()).throw(RuntimeError("down"))
        self.rt._hold_last_frame = lambda seconds: self.rt._stop.set()
        self.rt._recover_browser("x")                                  # returns instead of looping forever
        self.assertTrue(self.rt._stop.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
