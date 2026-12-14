#!/usr/bin/env python3
"""Page actions + saved logins for webpage cameras: validation, step order, timeouts and skips, the interaction with
auto-refresh and the crop selector, profile persistence and the login window. Fake DevTools and a fake clock only:
nothing is launched, no network, no sleeping."""
import base64, copy, io, json, os, re, sys, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-actions-")
sys.path[:0] = [ROOT]
import camera, crop, diagnostics, page_actions as pa, platform_compat, ui_server  # noqa: E402
from PIL import Image  # noqa: E402

LEGACY = {"id": "04e45a1d-478c-40f5-aed7-f2e8da6d9cda", "name": "Scanner", "url": "https://example.com/", "headless": True,
          "view_only": True, "dedicated_ip": True}
BOX = [320, 180, 640, 360, 1280, 720, 0, 0]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Page:
    """A fake page behind DevTools: answers Runtime.evaluate by looking at which script was sent."""

    def __init__(self):
        self.ready = "complete"
        self.elements = {}          # selector -> [x, y] (None = hidden / zero size)
        self.invalid = set()        # selectors querySelector throws on
        self.calls = []
        self.silent = False         # no answer at all (a hung page)
        self.boom = None            # method name that raises
        self.styles = {}

    def selector_of(self, expression):
        found = re.search(r'querySelector\(("(?:[^"\\]|\\.)*")\)', expression)
        return json.loads(found.group(1)) if found else None

    def __call__(self, method, params=None, timeout=2):
        self.calls.append((method, params, timeout))
        if self.boom == method:
            raise RuntimeError("devtools exploded")
        if self.silent:
            return None
        if method != "Runtime.evaluate":
            return {"id": 1, "result": {}}
        expression = params["expression"]
        selector = self.selector_of(expression)
        if expression == "document.readyState":
            value = self.ready
        elif selector in self.invalid:
            value = "invalid"
        elif "b2o-action-" in expression:
            self.styles[re.search(r'b2o-action-\d+', expression).group(0)] = selector
            value = True
        elif "r.left+r.width/2" in expression:
            value = self.elements.get(selector)
        elif "scrollIntoView" in expression:
            value = True if selector in self.elements else None
        elif "window.scrollTo" in expression:
            value = True
        elif selector is not None:   # the crop selector look-up
            value = BOX if selector in self.elements else None
        else:
            value = None
        return {"id": 1, "result": {"result": {"value": value}}}

    def kinds(self):
        """The calls reduced to what they were: ready / click:x,y / key:Enter / style / scroll / crop."""
        out = []
        for method, params, _timeout in self.calls:
            if method == "Input.dispatchMouseEvent":
                out.append("mouse:" + params["type"])
            elif method == "Input.dispatchKeyEvent":
                out.append("key:" + params["type"] + ":" + params["key"])
            else:
                e = params["expression"]
                out.append("ready" if e == "document.readyState" else "style" if "b2o-action-" in e else
                           "scroll" if "window.scrollTo" in e or ("scrollIntoView" in e and "r.left" not in e) else
                           "locate" if "r.left+r.width/2" in e else "crop")
        return out


def runner(steps, clock=None, **kw):
    clock = clock or Clock()
    logs = []
    run = pa.ActionRun(pa.clean_actions(steps), clock=clock, log=logs.append, **kw)
    return run, clock, logs


def drive(run, page, clock, dt=0.1, limit=2000):
    """Advance until the run is over, 'dt' seconds per capture-loop tick. Every tick may use at most 4 DevTools calls (a click is a look-up plus three input events)."""
    ticks = 0
    while run.active and ticks < limit:
        before = len(page.calls)
        run.advance(page)
        assert len(page.calls) - before <= 4, "one tick did more than one bounded piece of work"
        clock.t += dt
        ticks += 1
    return ticks


class Validation(unittest.TestCase):
    def test_nothing_means_none(self):
        for empty in (None, [], False, ()):
            self.assertIsNone(pa.clean_actions(empty))
        self.assertIsNone(pa.safe_actions("garbage"))
        self.assertIsNone(pa.safe_actions([{"type": "eval", "js": "alert(1)"}]))

    def test_all_types_normalised(self):
        steps = pa.clean_actions([
            {"type": "click", "selector": "  #accept  ", "timeout_ms": "8000", "junk": 1},
            {"type": "scroll", "selector": ".map"}, {"type": "scroll", "x": "10", "y": 200}, {"type": "wait", "ms": 1500},
            {"type": "key", "key": "Enter"}, {"type": "key", "key": "a"}, {"type": "hide", "selector": ".ad > iframe"},
            {"type": "css", "css": "body { zoom: 1 }"}])
        self.assertEqual(steps[0], {"type": "click", "selector": "#accept", "timeout_ms": 8000})
        self.assertEqual(steps[1], {"type": "scroll", "selector": ".map"})
        self.assertEqual(steps[2], {"type": "scroll", "x": 10, "y": 200})
        self.assertEqual([s["type"] for s in steps], ["click", "scroll", "scroll", "wait", "key", "key", "hide", "css"])

    def test_rejects_with_the_step_number(self):
        bad = [({"type": "run"}, "Step 1"), ({"type": "click"}, "Step 1"), ({"type": "click", "selector": "a{b}"}, "Step 1"),
               ({"type": "click", "selector": "a<b"}, "Step 1"), ({"type": "click", "selector": "x" * 201}, "Step 1"),
               ({"type": "click", "selector": "a\nb"}, "Step 1"), ({"type": "click", "selector": "a", "timeout_ms": 100}, "Step 1"),
               ({"type": "click", "selector": "a", "timeout_ms": 30000}, "Step 1"), ({"type": "scroll"}, "Step 1"),
               ({"type": "scroll", "x": -1, "y": 0}, "Step 1"), ({"type": "scroll", "x": 1.5, "y": 0}, "Step 1"),
               ({"type": "scroll", "x": True, "y": 0}, "Step 1"), ({"type": "wait", "ms": 50}, "Step 1"),
               ({"type": "wait", "ms": 30001}, "Step 1"), ({"type": "wait"}, "Step 1"), ({"type": "wait", "ms": "soon"}, "Step 1"),
               ({"type": "key", "key": "F5"}, "Step 1"), ({"type": "key", "key": "ab"}, "Step 1"), ({"type": "key", "key": 5}, "Step 1"),
               ({"type": "css", "css": "  "}, "Step 1"), ({"type": "css", "css": "a" * 4001}, "Step 1"),
               ({"type": "css", "css": "a\x00"}, "Step 1"), ("click", "Step 1")]
        for step, label in bad:
            with self.assertRaises(ValueError, msg=str(step)) as ctx:
                pa.clean_actions([{"type": "wait", "ms": 100}, step] if False else [step])
            self.assertIn(label, str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            pa.clean_actions([{"type": "wait", "ms": 100}, {"type": "wait", "ms": 100}, {"type": "hide"}])
        self.assertIn("Step 3", str(ctx.exception))

    def test_step_cap(self):
        ok = [{"type": "wait", "ms": 100}] * pa.MAX_STEPS
        self.assertEqual(len(pa.clean_actions(ok)), pa.MAX_STEPS)
        with self.assertRaises(ValueError):
            pa.clean_actions(ok + [{"type": "wait", "ms": 100}])
        with self.assertRaises(ValueError):
            pa.clean_actions({"type": "wait"})

    def test_summary_never_leaks_selectors_or_css(self):
        text = json.dumps(pa.summary([{"type": "click", "selector": "#secret-site-thing"}, {"type": "css", "css": "a{}"}, 5, None]))
        self.assertEqual(text, '[{"type": "click"}, {"type": "css"}]')
        self.assertEqual(pa.summary("x"), [])


class Scripts(unittest.TestCase):
    def test_values_are_embedded_through_json(self):
        nasty = 'a"]; alert(1); //\' + "'
        for expression in (pa.locate_expression(nasty), pa.scroll_expression({"selector": nasty}),
                           pa.style_expression(3, selector=nasty), pa.style_expression(4, css=nasty)):
            self.assertIn(json.dumps(nasty), expression)
        self.assertNotIn("eval(", pa.locate_expression("a") + pa.style_expression(0, css="a"))
        self.assertIn("b2o-action-7", pa.style_expression(7, css="x"))
        self.assertIn("display:none !important", pa.style_expression(0, selector=".ad"))

    def test_scroll_position_is_integers_only(self):
        self.assertEqual(pa.scroll_expression({"x": 5, "y": 900}), "(function(){window.scrollTo(5,900);return true;})()")

    def test_key_and_mouse_events(self):
        down, up = pa.key_events("Enter")
        self.assertEqual((down[0], down[1]["type"], down[1]["key"], down[1]["text"], down[1]["windowsVirtualKeyCode"]),
                         ("Input.dispatchKeyEvent", "keyDown", "Enter", "\r", 13))
        self.assertEqual(up[1]["type"], "keyUp")
        self.assertEqual(pa.key_events("Escape")[0][1].get("text"), None)
        a = pa.key_events("a")[0][1]
        self.assertEqual((a["key"], a["code"], a["text"], a["windowsVirtualKeyCode"]), ("a", "KeyA", "a", 65))
        self.assertEqual(pa.key_events("7")[0][1]["code"], "Digit7")
        self.assertEqual([m[1]["type"] for m in pa.mouse_events(10, 20)], ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertEqual(pa.mouse_events(10, 20)[1][1]["clickCount"], 1)


class Running(unittest.TestCase):
    def test_steps_run_in_order_after_the_page_has_loaded(self):
        page = Page()
        page.elements = {"#accept": [50, 60]}
        run, clock, logs = runner([{"type": "click", "selector": "#accept"}, {"type": "wait", "ms": 1000},
                                   {"type": "hide", "selector": ".ad"}, {"type": "scroll", "x": 0, "y": 500},
                                   {"type": "key", "key": "Escape"}, {"type": "css", "css": "a{color:red}"}])
        run.start()
        drive(run, page, clock)
        self.assertEqual(run.state, "done")
        self.assertEqual(page.kinds(), ["ready", "locate", "mouse:mouseMoved", "mouse:mousePressed", "mouse:mouseReleased",
                                        "style", "scroll", "key:keyDown:Escape", "key:keyUp:Escape", "style"])
        self.assertEqual([r[2] for r in run.results], ["ok"] * 6)
        self.assertEqual(logs, [])   # a clean run is silent
        self.assertEqual(page.styles, {"b2o-action-2": ".ad", "b2o-action-5": None})
        mouse = [p for m, p, _ in page.calls if m == "Input.dispatchMouseEvent"]
        self.assertEqual((mouse[1]["x"], mouse[1]["y"]), (50.0, 60.0))

    def test_waits_for_the_load_holdoff_then_ready(self):
        page = Page()
        page.ready = "loading"
        run, clock, logs = runner([{"type": "hide", "selector": ".x"}])
        run.start()
        run.advance(page)
        self.assertEqual(page.calls, [])                 # the old document still reads "complete" for a moment
        clock.t += pa.READY_HOLDOFF
        run.advance(page)
        self.assertEqual(page.kinds(), ["ready"])
        self.assertTrue(run.active and run.state == "loading")
        page.ready = "complete"
        clock.t += pa.RETRY_EVERY
        run.advance(page)
        self.assertEqual(run.state, "running")
        drive(run, page, clock)
        self.assertEqual(run.state, "done")

    def test_a_load_event_ends_the_wait_at_once(self):
        page = Page()
        page.ready = "loading"
        run, clock, logs = runner([{"type": "hide", "selector": ".x"}])
        run.start()
        run.note_load()                                   # too early: before the hold-off, the old page's event
        self.assertEqual(run.state, "loading")
        clock.t += pa.READY_HOLDOFF
        run.note_load()
        run.advance(page)
        self.assertEqual(run.state, "running")

    def test_a_page_that_never_finishes_loading_does_not_hold_the_steps_back(self):
        page = Page()
        page.ready = "loading"
        run, clock, logs = runner([{"type": "hide", "selector": ".x"}])
        run.start()
        drive(run, page, clock, dt=0.5)
        self.assertEqual(run.state, "done")
        self.assertTrue(any("still loading" in line for line in logs))
        self.assertEqual(page.kinds().count("style"), 1)

    def test_missing_element_is_retried_then_skipped_and_the_run_goes_on(self):
        page = Page()
        run, clock, logs = runner([{"type": "click", "selector": "#nope", "timeout_ms": 2000}, {"type": "hide", "selector": ".ad"}])
        run.start()
        drive(run, page, clock)
        self.assertEqual([r[2] for r in run.results], ["not found within 2 s", "ok"])
        self.assertEqual(page.kinds().count("locate"), 4 + 1)   # ~every 0.5 s for 2 s (plus the first look)
        self.assertEqual(page.kinds().count("style"), 1)
        self.assertTrue(any("step 1 (click) skipped" in line for line in logs))
        self.assertNotIn("mouse:mousePressed", page.kinds())

    def test_element_that_shows_up_late_is_clicked(self):
        page = Page()
        run, clock, logs = runner([{"type": "click", "selector": "#late"}])
        run.start()
        for _ in range(30):
            run.advance(page)
            clock.t += 0.1
        page.elements["#late"] = [5, 5]
        drive(run, page, clock)
        self.assertEqual(run.results[0][2], "ok")
        self.assertIn("mouse:mouseReleased", page.kinds())

    def test_hidden_element_counts_as_missing(self):
        page = Page()
        page.elements = {"#h": None}
        run, clock, logs = runner([{"type": "click", "selector": "#h", "timeout_ms": 500}])
        run.start()
        drive(run, page, clock)
        self.assertTrue(run.results[0][2].startswith("not found"))

    def test_invalid_selector_is_skipped_at_once(self):
        page = Page()
        page.invalid = {"a[", "b["}
        run, clock, logs = runner([{"type": "click", "selector": "a["}, {"type": "hide", "selector": "b["}, {"type": "wait", "ms": 100}])
        run.start()
        drive(run, page, clock)
        self.assertEqual([r[2] for r in run.results], ["the selector is not valid"] * 2 + ["ok"])
        self.assertEqual(page.kinds().count("locate"), 1)

    def test_a_silent_page_never_hangs_the_run(self):
        page = Page()
        page.silent = True
        run, clock, logs = runner([{"type": "hide", "selector": ".a"}, {"type": "click", "selector": "#b", "timeout_ms": 1000},
                                   {"type": "key", "key": "Tab"}, {"type": "scroll", "x": 1, "y": 1}])
        run.start()
        ticks = drive(run, page, clock)
        self.assertEqual(run.state, "done")
        self.assertLess(ticks, 400)
        self.assertEqual(len(run.results), 4)
        self.assertNotIn("ok", [r[2] for r in run.results])

    def test_an_exception_in_a_step_is_contained(self):
        page = Page()
        page.boom = "Input.dispatchKeyEvent"
        run, clock, logs = runner([{"type": "key", "key": "Enter"}, {"type": "hide", "selector": ".a"}])
        run.start()
        drive(run, page, clock)
        self.assertTrue(run.results[0][2].startswith("error (devtools exploded"))
        self.assertEqual(run.results[1][2], "ok")

    def test_the_whole_run_has_a_time_limit(self):
        page = Page()
        run, clock, logs = runner([{"type": "wait", "ms": 30000}] * 5)
        run.start()
        drive(run, page, clock, dt=1.0)
        self.assertEqual(run.state, "done")
        self.assertLessEqual(len(run.results), 3)
        self.assertTrue(any("time limit" in line for line in logs))
        self.assertLessEqual(clock.t - run.started_at, pa.MAX_RUN_SECONDS + 2)

    def test_wait_steps_do_not_block_the_loop(self):
        page = Page()
        run, clock, logs = runner([{"type": "wait", "ms": 5000}])
        run.start()
        run.advance(page)
        clock.t += pa.READY_HOLDOFF
        for _ in range(3):
            run.advance(page)
        before = clock.t
        run.advance(page)
        self.assertTrue(run.active)           # returns at once and leaves the wait pending
        clock.t = before + 5.1
        run.advance(page)
        run.advance(page)
        self.assertEqual(run.state, "done")

    def test_no_steps_never_runs(self):
        run, clock, logs = runner([])
        run.start()
        self.assertFalse(run.active)
        run.note_load()
        self.assertFalse(run.active)

    def test_start_again_runs_from_the_top(self):
        page = Page()
        run, clock, logs = runner([{"type": "hide", "selector": ".a"}])
        run.start()
        drive(run, page, clock)
        run.start()                                  # an auto-refresh reload
        self.assertEqual((run.state, run.index, run.results), ("loading", 0, []))
        drive(run, page, clock)
        self.assertEqual(page.kinds().count("style"), 2)

    def test_load_events_rerun_only_for_a_page_that_loaded_by_itself(self):
        page = Page()
        run, clock, logs = runner([{"type": "hide", "selector": ".a"}])
        run.start()
        drive(run, page, clock)
        run.note_load()                              # a load right after the run: caused by its own clicks
        self.assertEqual(run.state, "done")
        clock.t += pa.RERUN_GAP + 1
        run.note_load()                              # the page reloaded itself later: run again
        self.assertEqual(run.state, "loading")
        run.note_load()                              # a second event while running changes nothing
        drive(run, page, clock)
        run.note_load()
        self.assertEqual(run.state, "done")          # and not again within RERUN_GAP

    def test_configure_stops_a_run(self):
        run, clock, logs = runner([{"type": "wait", "ms": 1000}])
        run.start()
        run.configure(pa.clean_actions([{"type": "hide", "selector": ".b"}]))
        self.assertFalse(run.active)
        self.assertEqual(run.steps[0]["selector"], ".b")


class CameraWiring(unittest.TestCase):
    def runtime(self, **extra):
        spec = copy.deepcopy(LEGACY)
        spec.update(extra)
        logs = []
        rt = camera.CameraRuntime(spec, logs.append)
        rt.state, rt.logs = "running", logs
        rt._cdp = mock.Mock()
        rt._cdp.send.side_effect = self._send
        self.sent = []
        return rt

    def _send(self, method, params=None):
        self.sent.append((method, params))
        return len(self.sent)

    def run_loop(self, rt, page, frames=12):
        written = []
        rt._write_frame = lambda payload: (written.append(payload), len(written) >= frames and rt._stop.set())
        rt._stop.clear()
        rt.fps = 30
        buffer = io.BytesIO()
        Image.new("RGB", (1280, 720), (10, 10, 10)).save(buffer, "JPEG")
        data = base64.b64encode(buffer.getvalue()).decode()

        def wait(request_ids, timeout):
            return {"id": max(request_ids), "result": {"data": data}} if request_ids else None

        rt._cdp_wait = wait
        rt._cdp_call = page
        thread = threading.Thread(target=rt._webpage_loop, daemon=True)
        thread.start()
        thread.join(15)
        rt._stop.set()
        self.assertFalse(thread.is_alive())
        return written

    def test_old_entries_have_no_actions(self):
        rt = self.runtime()
        self.assertEqual(rt._actions.steps, [])
        self.assertEqual(rt.spec, LEGACY)
        rt._run_actions()
        self.assertEqual(self.sent, [])

    def test_screen_sources_and_bad_entries_get_none(self):
        self.assertEqual(self.runtime(actions=[{"type": "nope"}])._actions.steps, [])
        spec = {"id": "11111111-2222-3333-4444-555555555555", "name": "W", "source_type": "window", "window_id": 3,
                "app_name": "X", "url": "", "actions": [{"type": "wait", "ms": 100}]}
        self.assertEqual(camera.CameraRuntime(spec, lambda m: None)._actions.steps, [])

    def test_actions_run_before_the_crop_selector_is_looked_up(self):
        page = Page()
        page.elements = {"#banner": [10, 10], "#map": [0, 0]}
        rt = self.runtime(crop=crop.clean_crop({"mode": "selector", "selector": "#map"}),
                          actions=[{"type": "click", "selector": "#banner"}, {"type": "hide", "selector": ".ad"}])
        rt._actions.start()
        with mock.patch.object(pa, "READY_HOLDOFF", 0.0):
            frames = self.run_loop(rt, page, frames=40)
        kinds = page.kinds()
        self.assertIn("crop", kinds)
        self.assertLess(max(i for i, k in enumerate(kinds) if k in ("mouse:mouseReleased", "style")), kinds.index("crop"))
        self.assertEqual(kinds.count("locate"), 1)
        self.assertTrue(rt._crop.found and rt._actions.state == "done")
        self.assertGreaterEqual(len(frames), 40)

    def test_frames_keep_flowing_while_steps_wait(self):
        page = Page()
        rt = self.runtime(actions=[{"type": "wait", "ms": 600}, {"type": "hide", "selector": ".a"}])
        rt._actions.start()
        with mock.patch.object(pa, "READY_HOLDOFF", 0.0):
            frames = self.run_loop(rt, page, frames=30)
        self.assertGreaterEqual(len(frames), 30)
        self.assertEqual(rt.frames, len(frames))

    def test_a_reload_starts_the_actions_again_and_the_crop_waits(self):
        rt = self.runtime(crop=crop.clean_crop({"mode": "selector", "selector": "#map"}), actions=[{"type": "hide", "selector": ".a"}])
        rt._cdp_call = lambda method, params=None, timeout=2: {"id": 1, "result": {}}
        rt._apply_viewport = lambda *a, **k: None
        rt._actions.start()
        page = Page()
        drive(rt._actions, page, Clock())      # (its own clock: just proves a finished run)
        rt._reload_page()
        self.assertEqual(rt._actions.state, "loading")
        self.assertTrue(rt._actions.active)

    def test_load_event_reaches_the_runner(self):
        rt = self.runtime(actions=[{"type": "hide", "selector": ".a"}])
        rt._actions.start()
        rt._actions._not_before = 0.0
        rt._cdp = mock.Mock()
        rt._cdp.recv_json.side_effect = [{"method": "Page.loadEventFired", "params": {}}, {"id": 5, "result": {}}]
        self.assertEqual(rt._cdp_wait({5}, 5)["id"], 5)
        self.assertTrue(rt._actions._loaded)

    def test_live_edit_restarts_the_run_with_the_new_steps(self):
        rt = self.runtime(actions=[{"type": "wait", "ms": 1000}])
        spec = dict(LEGACY, actions=pa.clean_actions([{"type": "hide", "selector": ".b"}, {"type": "key", "key": "a"}]))
        rt.apply_actions(spec)
        self.assertEqual([s["type"] for s in rt._actions.steps], ["hide", "key"])
        self.assertEqual(rt._actions.state, "loading")
        self.assertTrue(any("page actions updated (hide, press key)" in line for line in rt.logs))
        rt.apply_actions(dict(LEGACY))
        self.assertEqual((rt._actions.steps, rt._actions.active), ([], False))

    def test_actions_do_not_change_the_stream(self):
        rt = self.runtime(actions=[{"type": "hide", "selector": ".a"}])
        self.assertFalse(rt._needs_scale)    # headless, no crop: still no scaler


class Config(unittest.TestCase):
    BODY = {"name": "A", "url": "https://example.com/"}

    def test_saved_only_when_the_form_sends_steps(self):
        self.assertNotIn("actions", ui_server.Controller.clean_spec(dict(self.BODY)))
        self.assertNotIn("actions", ui_server.Controller.clean_spec(dict(self.BODY, actions=None)))
        self.assertNotIn("actions", ui_server.Controller.clean_spec(dict(self.BODY, actions=[])))
        spec = ui_server.Controller.clean_spec(dict(self.BODY, actions=[{"type": "click", "selector": "#ok", "x": 9}]))
        self.assertEqual(spec["actions"], [{"type": "click", "selector": "#ok"}])

    def test_invalid_is_refused_and_screen_sources_ignore_it(self):
        with self.assertRaises(ValueError):
            ui_server.Controller.clean_spec(dict(self.BODY, actions=[{"type": "click"}]))
        spec = ui_server.Controller.clean_screen_spec({"name": "S", "window_id": 4, "app_name": "Safari", "actions": [{"type": "wait", "ms": 100}]}, "window")
        self.assertNotIn("actions", spec)

    def test_editable_on_a_live_camera(self):
        old, new = dict(LEGACY), dict(LEGACY, actions=[{"type": "hide", "selector": ".a"}])
        self.assertTrue(ui_server.Controller.crop_only_change(old, new))
        self.assertTrue(ui_server.Controller.stream_only_change(old, new))
        self.assertFalse(ui_server.Controller.crop_only_change(old, dict(new, name="B")))

    def test_diagnostics_keep_step_types_only(self):
        cfg = {"cameras": [dict(LEGACY, actions=[{"type": "click", "selector": "#login-secret-form"},
                                                  {"type": "css", "css": ".private-site-name{}"}])]}
        text = json.dumps(diagnostics.redact_config(cfg))
        self.assertNotIn("login-secret-form", text)
        self.assertNotIn("private-site-name", text)
        self.assertIn('"click"', text)


class Profiles(unittest.TestCase):
    def test_profile_is_per_camera_and_outside_the_app(self):
        path = camera.profile_dir(LEGACY["id"])
        self.assertEqual(os.path.dirname(path), camera._profiles_root())
        self.assertTrue(path.startswith(platform_compat.support_dir_path()))
        self.assertFalse(os.path.realpath(path).startswith(os.path.realpath(ROOT) + os.sep))   # never inside the app / bundle
        self.assertNotEqual(camera.profile_dir("a" * 8), path)
        self.assertEqual(os.path.basename(path), LEGACY["id"])                        # keyed by the camera id: no version, no path

    def test_chrome_gets_the_profile_and_the_stable_cookie_store(self):
        rt = camera.CameraRuntime(copy.deepcopy(LEGACY), lambda m: None)
        rt.cdp_port = 9300
        commands = []
        with mock.patch.object(camera.subprocess, "Popen") as popen, mock.patch.object(camera, "_cleanup_stale_profile_chrome"), \
                mock.patch.object(camera.time, "sleep"), mock.patch.object(camera.time, "monotonic", side_effect=[0, 0, 5, 5, 5]):
            popen.return_value.poll.return_value = None
            rt._start_chrome("/usr/bin/chrome")
            commands.append(popen.call_args[0][0])
        command = commands[0]
        self.assertIn("--user-data-dir=" + camera.profile_dir(LEGACY["id"]), command)
        for flag in ("--password-store=basic", "--use-mock-keychain"):   # a fixed key: no Keychain prompt, readable after an update
            self.assertIn(flag, command)

    def test_the_id_and_so_the_profile_survive_an_edit(self):
        spec = ui_server.Controller.clean_spec({"name": "New name", "url": "https://example.com/other"}, LEGACY["id"])
        self.assertEqual(camera.profile_dir(spec["id"]), camera.profile_dir(LEGACY["id"]))

    def test_only_deleting_a_camera_removes_its_profile(self):
        path = camera.profile_dir(LEGACY["id"])
        os.makedirs(path, exist_ok=True)
        open(os.path.join(path, "Cookies"), "w").close()
        self.assertTrue(os.path.exists(os.path.join(path, "Cookies")))
        self.assertFalse(ui_server.Controller.remove_profile("../../etc"))
        self.assertTrue(os.path.exists(os.path.join(path, "Cookies")))
        self.assertTrue(ui_server.Controller.remove_profile(LEGACY["id"]))
        self.assertFalse(os.path.exists(path))

    def test_chrome_is_asked_to_quit_so_the_cookies_reach_the_disk(self):
        rt = camera.CameraRuntime(copy.deepcopy(LEGACY), lambda m: None)
        rt._cdp = mock.Mock()
        rt._chrome = mock.Mock()
        polls = iter([None, None, 0, 0, 0])
        rt._chrome.poll.side_effect = lambda: next(polls)
        with mock.patch.object(camera.time, "sleep"), mock.patch.object(camera, "_kill_group") as kill:
            rt._shutdown_browser()
        rt._cdp = None
        self.assertEqual(kill.call_count, 1)    # (still called: it returns at once for an exited process)
        self.assertIsNone(rt._chrome)

    def test_browser_close_is_sent_first(self):
        rt = camera.CameraRuntime(copy.deepcopy(LEGACY), lambda m: None)
        cdp = mock.Mock()
        rt._cdp = cdp
        rt._chrome = mock.Mock()
        rt._chrome.poll.return_value = None
        with mock.patch.object(camera.time, "sleep"), mock.patch.object(camera.time, "monotonic", side_effect=[0, 0, 1, 99]), \
                mock.patch.object(camera, "_kill_group") as kill:
            rt._shutdown_browser()
        self.assertEqual(cdp.send.call_args_list[0][0][0], "Browser.close")
        self.assertEqual(kill.call_count, 1)    # it did not exit in time: the signals follow

    def test_a_dead_connection_does_not_stop_the_shutdown(self):
        rt = camera.CameraRuntime(copy.deepcopy(LEGACY), lambda m: None)
        rt._cdp = mock.Mock()
        rt._cdp.send.side_effect = OSError("closed")
        rt._chrome = mock.Mock()
        rt._chrome.poll.return_value = None
        with mock.patch.object(camera, "_kill_group") as kill:
            rt._shutdown_browser()
        self.assertEqual(kill.call_count, 1)


class FakeProcess:
    def __init__(self):
        self.exited = threading.Event()

    def poll(self):
        return 0 if self.exited.is_set() else None

    def wait(self):
        self.exited.wait(10)


class LoginWindow(unittest.TestCase):
    def controller(self, **spec_extra):
        ctl = ui_server.Controller()
        spec = dict(copy.deepcopy(LEGACY), **spec_extra)
        ctl.config["cameras"] = [spec]
        ctl.save = lambda: None
        ctl.log = lambda message: None
        return ctl, spec

    def test_command_is_a_normal_window_on_the_camera_profile(self):
        command = camera.login_window_command("/usr/bin/chrome", "/data/profiles/x", "https://example.com/")
        self.assertEqual(command[0], "/usr/bin/chrome")
        self.assertIn("--user-data-dir=/data/profiles/x", command)
        self.assertEqual(command[-1], "https://example.com/")
        for flag in ("--password-store=basic", "--use-mock-keychain"):
            self.assertIn(flag, command)
        self.assertFalse([a for a in command if "remote-debugging" in a or "headless" in a or a.startswith("--app")])

    def test_not_available_without_a_screen(self):
        with mock.patch.object(platform_compat, "linux_runtime", lambda: True):
            ok, reason = camera.login_window_supported()
            self.assertFalse(ok)
            self.assertIn("Docker", reason)
            with self.assertRaises(RuntimeError):
                camera.launch_login_window(LEGACY)
            ctl, spec = self.controller()
            with self.assertRaises(RuntimeError):
                ctl.open_login_window(spec["id"])

    def test_a_running_camera_is_stopped_then_restarted_when_the_window_closes(self):
        ctl, spec = self.controller()
        process = FakeProcess()
        ctl.runtimes[spec["id"]] = mock.Mock(state="running")
        stopped, started = [], threading.Event()
        ctl.stop_many = lambda specs: stopped.extend(s["id"] for s in specs)
        ctl.start_many = lambda specs: started.set()
        before = json.dumps(ctl.config, sort_keys=True)
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")), \
                mock.patch.object(camera, "launch_login_window", lambda s, log=None: process):
            self.assertEqual(ctl.open_login_window(spec["id"]), {"open": True, "was_running": True})
            self.assertEqual(stopped, [spec["id"]])
            self.assertTrue(ctl.login_window_open(spec["id"]))
            self.assertEqual(ctl.open_login_window(spec["id"]), {"open": True})   # a second click changes nothing
            self.assertEqual(stopped, [spec["id"]])
            self.assertTrue(ctl.state()["cameras"][0]["login_window"])
            process.exited.set()
            self.assertTrue(started.wait(5))
        self.assertFalse(ctl.login_window_open(spec["id"]))
        self.assertEqual(json.dumps(ctl.config, sort_keys=True), before)   # nothing was written to the camera entry

    def test_a_stopped_camera_stays_stopped(self):
        ctl, spec = self.controller()
        process = FakeProcess()
        ctl.start_many = mock.Mock()
        ctl.stop_many = mock.Mock()
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")), \
                mock.patch.object(camera, "launch_login_window", lambda s, log=None: process):
            self.assertEqual(ctl.open_login_window(spec["id"])["was_running"], False)
            ctl.stop_many.assert_not_called()
            process.exited.set()
            for _ in range(100):
                if not ctl.login_window_open(spec["id"]) and not ctl.login_windows:
                    break
                threading.Event().wait(0.05)
        ctl.start_many.assert_not_called()

    def test_start_is_refused_while_the_window_is_open(self):
        ctl, spec = self.controller()
        process = FakeProcess()
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")), \
                mock.patch.object(camera, "launch_login_window", lambda s, log=None: process):
            ctl.open_login_window(spec["id"])
            logs = []
            ctl.log = logs.append
            ctl.start_many([spec])
            self.assertTrue(any("Close the login window first" in line for line in logs))
            self.assertNotIn(spec["id"], ctl.runtimes)
            with mock.patch.object(camera, "_kill_group", lambda p: p.exited.set()) as _:
                self.assertEqual(ctl.close_login_window(spec["id"]), {"open": False})
            for _ in range(100):
                if not ctl.login_windows:
                    break
                threading.Event().wait(0.05)
        self.assertFalse(ctl.login_windows)

    def test_only_webpage_cameras_and_known_ids(self):
        ctl, spec = self.controller()
        with self.assertRaises(LookupError):
            ctl.open_login_window("00000000-0000-0000-0000-000000000000")
        ctl.config["cameras"][0] = {"id": "11111111-2222-3333-4444-555555555555", "name": "W", "source_type": "window",
                                    "window_id": 3, "app_name": "X", "url": ""}
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")):
            with self.assertRaises(ValueError):
                ctl.open_login_window("11111111-2222-3333-4444-555555555555")

    def test_launch_uses_the_camera_profile_and_reports_an_immediate_exit(self):
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")), mock.patch.object(camera, "chrome_path", lambda: "/usr/bin/chrome"), \
                mock.patch.object(camera, "_cleanup_stale_profile_chrome") as cleanup, mock.patch.object(camera.subprocess, "Popen", return_value=process) as popen, \
                mock.patch.object(camera.time, "sleep"), mock.patch.object(camera.time, "monotonic", side_effect=[0, 0.5, 2]):
            self.assertIs(camera.launch_login_window(LEGACY), process)
        self.assertIn("--user-data-dir=" + camera.profile_dir(LEGACY["id"]), popen.call_args[0][0])
        cleanup.assert_called_once()
        process.poll.return_value = 1
        with mock.patch.object(camera, "login_window_supported", lambda: (True, "")), mock.patch.object(camera, "chrome_path", lambda: "/usr/bin/chrome"), \
                mock.patch.object(camera, "_cleanup_stale_profile_chrome"), mock.patch.object(camera.subprocess, "Popen", return_value=process), \
                mock.patch.object(camera.time, "sleep"), mock.patch.object(camera.time, "monotonic", side_effect=[0, 0.5, 2]):
            with self.assertRaises(RuntimeError):
                camera.launch_login_window(LEGACY)


class Routes(unittest.TestCase):
    """The real HTTP handler: saving steps, the state fields and the login route."""

    @classmethod
    def setUpClass(cls):
        import urllib.request, urllib.error
        from http.server import ThreadingHTTPServer
        cls.urllib = urllib
        cls.ctl = ui_server.Controller()
        cls.ctl.start_many = lambda specs: None
        cls.ctl.stop_many = lambda specs: None
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        cls.httpd.daemon_threads = True
        ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = cls.ctl, "tok", cls.httpd
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def req(self, method, path, body=None):
        r = self.urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode())
        r.add_header("X-Auth-Token", "tok")
        if body is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with self.urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except self.urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"null")

    def test_save_state_and_login(self):
        status, cam = self.req("POST", "/api/cameras", {"name": "Radar", "url": "https://example.com", "actions": [{"type": "hide", "selector": ".ad"}]})
        self.assertEqual(status, 201)
        self.assertEqual(cam["actions"], [{"type": "hide", "selector": ".a" + "d"}])
        self.assertEqual(self.req("POST", "/api/cameras", {"name": "Bad", "url": "https://example.com", "actions": [{"type": "js", "code": "1"}]})[0], 400)
        _, state = self.req("GET", "/api/state")
        item = [c for c in state["cameras"] if c["id"] == cam["id"]][0]
        self.assertEqual((item["actions"], item["login_window"]), ([{"type": "hide", "selector": ".ad"}], False))
        self.assertIn("available", state["login_window"])
        self.assertEqual(self.req("POST", "/api/cameras/%s/login" % cam["id"], {"action": "fly"})[0], 400)
        self.assertEqual(self.req("POST", "/api/cameras/%s/login" % cam["id"], {"action": "close"}), (200, {"open": False}))
        self.assertEqual(self.req("POST", "/api/cameras/00000000-0000-0000-0000-000000000000/login", {})[0], 404)
        with mock.patch.object(camera, "login_window_supported", lambda: (False, "no screen here")):
            status, body = self.req("POST", "/api/cameras/%s/login" % cam["id"], {"action": "open"})
        self.assertGreaterEqual(status, 400)
        self.assertIn("no screen here", json.dumps(body))
        status, same = self.req("PUT", "/api/cameras/" + cam["id"], {"name": "Radar 2", "url": "https://example.com", "actions": [{"type": "wait", "ms": 500}]})
        self.assertEqual((status, same["actions"]), (200, [{"type": "wait", "ms": 500}]))
        status, same = self.req("PUT", "/api/cameras/" + cam["id"], {"name": "Radar 2", "url": "https://example.com", "actions": None})
        self.assertEqual(status, 200)
        self.assertNotIn("actions", self.ctl.get_spec(cam["id"]) if hasattr(self.ctl, "get_spec") else same)
        self.assertEqual(self.req("DELETE", "/api/cameras/" + cam["id"])[0], 200)


class UiSource(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(ROOT, "ui", name), encoding="utf-8") as f:
            return f.read()

    def test_form_has_the_sections_and_the_script_wires_them(self):
        html, js = self.read("index.html"), self.read("app.js")
        for ident in ("actList", "actAdd", "actAddType", "camLoginOpen", "camLoginNote", "actionsSection", "loginSection"):
            self.assertIn('id="%s"' % ident, html)
            if not ident.endswith("Section"):
                self.assertIn(ident, js)
        self.assertIn("After page load", html)
        self.assertIn("never sees or saves them", html)

    def test_rows_are_built_without_innerhtml(self):
        js = self.read("app.js")
        start, end = js.index("function actField"), js.index("// ---------- crop & zoom")
        self.assertNotIn("innerHTML", js[start:end])
        self.assertIn("actions: actState.length ?", js)          # null when empty: nothing written for old cameras

    def test_no_password_field_in_the_sign_in_section(self):
        html = self.read("index.html")
        section = html[html.index('id="loginSection"'):html.index('id="actionsSection"')]
        self.assertNotIn("password", section.lower().replace("passwords are typed", ""))


if __name__ == "__main__":
    unittest.main(verbosity=1)
