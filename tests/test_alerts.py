#!/usr/bin/env python3
"""Opt-in offline alerts (alerts.py): settings, event mapping, debounce / flap protection, payload, failure isolation,
config.json redaction of the webhook address, wiring (endpoints, UI, build lists). A fake clock and a fake HTTP post
are used: nothing sleeps, no thread starts and no network is touched.

    python3 tests/test_alerts.py
"""
import datetime, http.client, json, os, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-alerts-")
for _name in [k for k in os.environ if k.startswith("B2O_")]:
    del os.environ[_name]
sys.path[:0] = [ROOT]
import alerts, app_core, diagnostics, ui_server  # noqa: E402
from alerts import AlertManager  # noqa: E402

URL = "http://10.0.0.12:8123/api/webhook/very-secret-id"
ON = {"enabled": True, "webhook_url": URL, "storm_count": 3, "storm_minutes": 30}
TZ = datetime.timezone(datetime.timedelta(hours=-5))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Runtime:
    def __init__(self, name="Scanner", state="running", detail="10.0.0.200 (dedicated IP)"):
        self.name, self.state, self.detail, self.address_lost = name, state, detail, False
        self.refresh = {"count": 0, "last_reason": ""}

    def auto_refresh_info(self):
        return dict(self.refresh)


class Rig(unittest.TestCase):
    def setUp(self):
        self.clock, self.logs, self.posts, self.waits = Clock(), [], [], []
        self.runtimes = {"cam-1": Runtime()}
        self.settings = dict(ON)
        self.results = []          # scripted (ok, message) answers; default success
        self.manager = AlertManager(lambda: self.runtimes, lambda: self.settings, self.logs.append, post=self.post,
                                    clock=self.clock, now=lambda: datetime.datetime(2026, 12, 13, 21, 5, 7, tzinfo=TZ),
                                    version="2.0.0-alpha.14", host="wall-mac", submit=lambda job: job(), wait=self.waits.append)

    def post(self, url, body, timeout):
        self.posts.append((url, json.loads(body.decode("utf-8")), timeout))
        return self.results.pop(0) if self.results else (True, "HTTP 200")

    def events(self):
        return [payload["event"] for _url, payload, _t in self.posts]

    def tick(self, seconds=5):
        self.clock.t += seconds
        self.manager.check()


class EventMappingTests(Rig):
    def test_steady_running_camera_sends_nothing(self):
        for _ in range(5):
            self.tick()
        self.assertEqual(self.posts, [])

    def test_capture_failure_goes_offline_and_back(self):
        self.manager.check()
        cam = self.runtimes["cam-1"]
        cam.state, cam.detail = "error", "ffmpeg exited"
        self.tick()
        self.assertEqual(self.events(), ["camera_offline"])
        self.assertEqual(self.posts[0][1]["reason_code"], "capture_failure")
        self.assertEqual(self.posts[0][1]["reason"], "ffmpeg exited")
        cam.state = "running"
        self.tick()
        self.assertEqual(self.events(), ["camera_offline", "camera_online"])

    def test_permission_missing_reason_code(self):
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.runtimes["cam-1"].detail = "Screen Recording is not allowed. The camera is offline until then"
        self.tick()
        self.assertEqual(self.posts[0][1]["reason_code"], "permission_missing")

    def test_address_lost_sends_address_lost_and_offline(self):
        self.manager.check()
        cam = self.runtimes["cam-1"]
        cam.address_lost, cam.state, cam.detail = True, "error", "Address lost \u2014 re-adding"
        self.tick()
        self.assertEqual(sorted(self.events()), ["address_lost", "camera_offline"])
        self.assertTrue(all(p[1]["reason_code"] == "address_lost" for p in self.posts))
        self.tick(30)
        self.assertEqual(len(self.posts), 2)                    # still lost: no repeat
        cam.address_lost, cam.state = False, "running"
        self.tick(30)
        self.assertEqual(self.events()[-1], "camera_online")

    def test_camera_that_starts_offline_alerts(self):
        self.runtimes["cam-1"].state = "error"
        self.manager.check()
        self.assertEqual(self.events(), ["camera_offline"])

    def test_starting_and_stopped_cameras_are_quiet(self):
        self.runtimes["cam-1"].state = "starting"
        self.tick()
        self.runtimes["cam-1"].state = "stopped"
        self.tick()
        self.runtimes["cam-1"].state = "running"
        self.tick()
        self.assertEqual(self.posts, [])

    def test_online_alert_only_after_an_offline_alert_was_sent(self):
        cam = self.runtimes["cam-1"]
        self.settings["enabled"] = False                 # offline while alerts are off: nothing sent, state still tracked
        self.manager.check()
        cam.state = "error"
        self.tick()
        self.settings["enabled"] = True
        cam.state = "running"
        self.tick()
        self.assertEqual(self.posts, [])                 # no "recovered" without an offline alert

    def test_stopping_an_offline_camera_cancels_the_recovered_alert(self):
        cam = self.runtimes["cam-1"]
        self.manager.check()
        cam.state = "error"
        self.tick()
        cam.state = "stopped"
        self.tick()
        cam.state = "running"
        self.tick()
        self.assertEqual(self.events(), ["camera_offline"])

    def test_restart_through_starting_still_reports_recovery(self):
        cam = self.runtimes["cam-1"]
        self.manager.check()
        cam.state = "error"
        self.tick()
        cam.state = "starting"
        self.tick()
        cam.state = "running"
        self.tick()
        self.assertEqual(self.events(), ["camera_offline", "camera_online"])

    def test_removed_camera_is_forgotten(self):
        self.manager.check()
        self.runtimes.clear()
        self.manager.check()
        self.assertEqual(self.manager._status, {})

    def test_disabled_or_no_address_sends_nothing(self):
        for override in ({"enabled": False}, {"webhook_url": ""}):
            self.settings = {**ON, **override}
            self.runtimes = {"cam-1": Runtime()}
            self.manager.check()
            self.runtimes["cam-1"].state = "error"
            self.tick()
            self.assertEqual(self.posts, [])
            self.manager._status.clear()


class DebounceTests(Rig):
    def flap(self, cam):
        cam.state = "error"
        self.tick(10)
        cam.state = "running"
        self.tick(10)

    def test_same_event_at_most_once_per_five_minutes(self):
        cam = self.runtimes["cam-1"]
        self.manager.check()
        cam.state = "error"
        self.tick()
        cam.state = "running"
        self.tick(100)
        cam.state = "error"
        self.tick(100)                                       # 200 s after the first offline alert
        self.assertEqual(self.events(), ["camera_offline", "camera_online"])
        cam.state = "running"
        self.tick(10)                                        # online 210 s after the first: also debounced? no, 110 s since the last online
        self.assertEqual(self.events(), ["camera_offline", "camera_online"])
        cam.state = "error"
        self.tick(100)                                       # 310 s since the first offline alert: allowed again
        self.assertEqual(self.events(), ["camera_offline", "camera_online", "camera_offline"])

    def test_flapping_camera_sends_one_offline_and_one_online_per_window(self):
        cam = self.runtimes["cam-1"]
        self.manager.check()
        for _ in range(10):
            self.flap(cam)                                   # 200 s of flapping
        self.assertEqual(self.events(), ["camera_offline", "camera_online"])

    def test_event_types_and_cameras_are_debounced_independently(self):
        self.runtimes["cam-2"] = Runtime("Airnav")
        self.manager.check()
        for cam in self.runtimes.values():
            cam.state = "error"
        self.tick()
        self.assertEqual([p[1]["camera"] for p in self.posts], ["Scanner", "Airnav"])

    def test_after_the_window_a_new_alert_is_allowed(self):
        cam = self.runtimes["cam-1"]
        self.manager.check()
        cam.state = "error"
        self.tick()
        cam.state = "running"
        self.tick(301)
        cam.state = "error"
        self.tick(301)
        self.assertEqual(self.events(), ["camera_offline", "camera_online", "camera_offline"])


class RefreshStormTests(Rig):
    def refresh(self, total, reason="frozen"):
        self.runtimes["cam-1"].refresh = {"count": total, "last_reason": reason}

    def test_three_refreshes_in_thirty_minutes_fire_once(self):
        self.manager.check()
        self.refresh(1); self.tick(60)
        self.refresh(2); self.tick(600)
        self.assertEqual(self.posts, [])
        self.refresh(3); self.tick(600)
        self.assertEqual(self.events(), ["refresh_storm"])
        self.assertIn("3 auto-refreshes in 30 minutes", self.posts[0][1]["reason"])
        self.assertIn("frozen", self.posts[0][1]["reason"])
        self.tick(5)
        self.assertEqual(len(self.posts), 1)                 # the list was cleared: needs three new ones

    def test_old_refreshes_expire(self):
        self.manager.check()
        self.refresh(1); self.tick(10)
        self.refresh(2); self.tick(31 * 60)
        self.refresh(3); self.tick(10)
        self.assertEqual(self.posts, [])

    def test_refreshes_before_first_sight_and_counter_resets_do_not_count(self):
        self.refresh(7)
        self.manager.check()
        self.tick(10)
        self.assertEqual(self.posts, [])
        self.refresh(0); self.tick(10)                       # camera restarted: counter reset
        self.refresh(2); self.tick(10)
        self.assertEqual(self.posts, [])

    def test_threshold_is_configurable(self):
        self.settings = {**ON, "storm_count": 2, "storm_minutes": 5}
        self.manager.check()
        self.refresh(1); self.tick(60)
        self.refresh(2); self.tick(60)
        self.assertEqual(self.events(), ["refresh_storm"])


class PayloadAndDeliveryTests(Rig):
    def test_payload_fields_and_iso_offset_timestamp(self):
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        url, payload, timeout = self.posts[0]
        self.assertEqual(url, URL)
        self.assertEqual(timeout, alerts.TIMEOUT)
        for key in ("event", "camera", "camera_id", "reason", "timestamp", "app_version", "host"):
            self.assertIn(key, payload)
        self.assertEqual((payload["camera"], payload["camera_id"], payload["app_version"], payload["host"]),
                         ("Scanner", "cam-1", "2.0.0-alpha.14", "wall-mac"))
        self.assertEqual(payload["timestamp"], "2026-12-13T21:05:07-05:00")

    def test_one_retry_then_success_is_logged_without_the_address(self):
        self.results = [(False, "URLError"), (True, "HTTP 200")]
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        self.assertEqual((len(self.posts), self.waits), (2, [alerts.RETRY_WAIT]))
        self.assertTrue(any("camera_offline for Scanner: sent (HTTP 200)" in line for line in self.logs))
        self.assertNotIn("very-secret-id", "\n".join(self.logs))

    def test_failure_after_one_retry_is_logged_and_never_raises(self):
        self.results = [(False, "HTTP 500"), (False, "HTTP 500"), (False, "HTTP 500")]
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        self.assertEqual(len(self.posts), 2)                 # exactly one retry
        self.assertTrue(any("camera_offline for Scanner: failed (HTTP 500)" in line for line in self.logs))
        self.assertNotIn("10.0.0.12", "\n".join(self.logs))

    def test_post_that_raises_is_contained(self):
        def boom(url, body, timeout):
            raise RuntimeError("secret internals " + url)
        self.manager.post = boom
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        self.assertTrue(any("failed (RuntimeError)" in line for line in self.logs))
        self.assertNotIn("very-secret-id", "\n".join(self.logs))

    def test_submit_that_raises_does_not_break_check(self):
        def refuse(job):
            raise RuntimeError("queue gone")
        self.manager.submit = refuse
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        self.assertTrue(any("could not be queued" in line for line in self.logs))

    def test_one_broken_camera_does_not_stop_the_others(self):
        class Broken(Runtime):
            def auto_refresh_info(self):
                raise RuntimeError("no info")
        self.runtimes = {"bad": Broken("Bad"), "cam-1": Runtime()}
        self.manager.check()
        self.runtimes["cam-1"].state = "error"
        self.tick()
        self.assertEqual(self.events(), ["camera_offline"])
        self.assertTrue(any("Alert check for a camera failed" in line for line in self.logs))

    def test_runtime_list_failure_is_contained(self):
        def bad():
            raise RuntimeError("dictionary changed size during iteration")
        self.manager.get_runtimes = bad
        self.manager.check()
        self.assertTrue(any("could not read the cameras" in line for line in self.logs))

    def test_run_loop_survives_errors_and_stops_on_event(self):
        class Stop:
            def __init__(self):
                self.waits = []

            def wait(self, timeout):
                self.waits.append(timeout)
                return len(self.waits) > 2

        def explode():
            raise ValueError("x")
        self.manager.check = explode
        stop = Stop()
        self.manager.run(stop)
        self.assertEqual(stop.waits, [alerts.POLL_SECONDS] * 3)
        self.assertEqual(sum("Alert monitor error: ValueError" in line for line in self.logs), 2)

    def test_state_is_ready_before_the_first_check(self):
        fresh = AlertManager(dict, lambda: dict(ON), lambda _t: None)
        self.assertEqual((fresh._status, fresh._last_sent, fresh._offline_sent), ({}, {}, set()))
        self.assertIsNone(fresh._worker)                     # no thread until an alert is queued

    def test_send_test_uses_form_or_saved_address_and_ignores_debounce(self):
        self.assertEqual(self.manager.send_test(), (True, "HTTP 200"))
        self.assertEqual(self.manager.send_test("https://hooks.example.org/x"), (True, "HTTP 200"))
        self.assertEqual([p[0] for p in self.posts], [URL, "https://hooks.example.org/x"])
        payload = self.posts[0][1]
        self.assertEqual((payload["event"], payload["camera"]), ("test", "Test alert"))
        self.settings = {**ON, "webhook_url": ""}
        self.assertEqual(self.manager.send_test(), (False, "Add a webhook address first."))
        with self.assertRaises(ValueError):
            self.manager.send_test("ftp://nope")
        self.results = [(False, "timeout"), (False, "timeout")]
        self.settings = dict(ON)
        self.assertEqual(self.manager.send_test(), (False, "timeout"))

    def test_http_post_real_function_rejects_odd_schemes_and_never_raises(self):
        self.assertEqual(alerts.http_post("file:///etc/passwd", b"{}"), (False, "not an http(s) address"))
        with mock.patch("alerts.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = OSError("down")
            self.assertEqual(alerts.http_post("http://h/x", b"{}"), (False, "OSError"))
        class Response:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch("alerts.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = Response()
            self.assertEqual(alerts.http_post("http://h/x", b"{}"), (True, "HTTP 204"))

    def test_redirects_are_not_followed(self):
        self.assertIsNone(alerts._NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere/"))


class SettingsTests(unittest.TestCase):
    def test_defaults_and_no_write(self):
        config = {"cameras": []}
        view = alerts.settings_from_config(config)
        self.assertEqual(view, {"enabled": False, "webhook_url": "", "storm_count": 3, "storm_minutes": 30})
        self.assertEqual(config, {"cameras": []})            # reading never adds keys

    def test_apply_adds_keys_only_on_save(self):
        config = {"cameras": []}
        alerts.apply_settings(config, alerts.clean_settings({"enabled": True, "webhook_url": URL}))
        self.assertEqual(config["alerts"], {"enabled": True, "webhook_url": URL})
        alerts.apply_settings(config, {"storm_count": 4})
        self.assertEqual(alerts.settings_from_config(config)["storm_count"], 4)

    def test_validation(self):
        self.assertEqual(alerts.clean_settings({"webhook_url": "  https://h.example/a?b=1 "}), {"webhook_url": "https://h.example/a?b=1"})
        self.assertEqual(alerts.clean_settings({"webhook_url": ""}), {"webhook_url": ""})
        self.assertEqual(alerts.clean_settings({"storm_count": "5", "storm_minutes": 45}), {"storm_count": 5, "storm_minutes": 45})
        for bad in ({"webhook_url": "ftp://h/x"}, {"webhook_url": "javascript:alert(1)"}, {"webhook_url": "http://"},
                    {"webhook_url": "http://h/a b"}, {"webhook_url": "http://h:99999/x"}, {"webhook_url": "http://h/" + "a" * 600},
                    {"enabled": "yes"}, {"storm_count": 1}, {"storm_count": 51}, {"storm_count": True}, {"storm_count": "x"},
                    {"storm_minutes": 0}, {"storm_minutes": 1441}, ["not", "a", "dict"]):
            with self.assertRaises(ValueError, msg=str(bad)):
                alerts.clean_settings(bad)

    def test_corrupt_saved_values_fall_back_to_defaults(self):
        view = alerts.settings_from_config({"alerts": {"storm_count": 9999, "storm_minutes": "abc", "enabled": 1}})
        self.assertEqual((view["storm_count"], view["storm_minutes"], view["enabled"]), (3, 30, True))
        self.assertEqual(alerts.settings_from_config({"alerts": "junk"})["enabled"], False)


class RedactionTests(unittest.TestCase):
    def test_webhook_address_is_redacted_in_the_diagnostics_config_and_zip(self):
        config = {"cameras": [], "alerts": {"enabled": True, "webhook_url": URL, "storm_count": 3, "storm_minutes": 30}}
        out = diagnostics.redact_config(config)
        self.assertEqual(out["alerts"]["webhook_url"], "[REDACTED]")
        self.assertEqual((out["alerts"]["enabled"], out["alerts"]["storm_count"]), (True, 3))
        self.assertNotIn("very-secret-id", json.dumps(out))
        self.assertNotIn("10.0.0.12", json.dumps(out))

    def test_alert_log_lines_never_contain_the_address(self):
        line = f"Could not post {URL}"
        self.assertNotIn("very-secret-id", diagnostics.scrub_text(line))


class WiringTests(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
            return handle.read()

    def test_shipped_in_every_build_and_ci(self):
        import re
        self.assertRegex(self.read("build_app.sh"), r"(?m)^PY_FILES=\(.*\balerts\.py\b")
        self.assertIn('"alerts"', self.read("windows", "build_win.ps1"))
        self.assertIn("tests/test_alerts.py", self.read(".github", "workflows", "build-release.yml"))
        self.assertIn('"alias_watchdog.py", "alerts.py"', self.read("tests", "test_build_expiry.py"))
        self.assertIn("COPY *.py /app/", self.read("Dockerfile"))

    def test_ui_and_readme(self):
        html, js, readme = self.read("ui", "index.html"), self.read("ui", "app.js"), self.read("README.md")
        for needle in ('id="alertsPanel"', 'id="alertsEnabled"', 'id="alertsUrl"', 'id="alertsTest"', "Send test alert", 'id="alertsSave"'):
            self.assertIn(needle, html)
        for needle in ("/api/alerts/save", "/api/alerts/test", "wireAlerts()"):
            self.assertIn(needle, js)
        for needle in ("## Offline alerts", "/api/webhook/", "mobile_app", "platform: webhook", "refresh_storm"):
            self.assertIn(needle, readme)

    def test_alerts_module_has_no_third_party_or_camera_imports(self):
        source = self.read("alerts.py")
        for banned in ("import camera", "import netutil", "import ui_server", "import requests", "subprocess", " open("):
            self.assertNotIn(banned, source)


class ControllerTests(unittest.TestCase):
    """save_alerts / send_test_alert on a real Controller, and the HTTP endpoints. cameras.json lives in a temp HOME."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = ui_server.Controller()

    @classmethod
    def tearDownClass(cls):
        cls.ctl.close()

    def test_config_has_no_alerts_key_until_saved(self):
        self.assertNotIn("alerts", self.ctl.config)
        self.assertEqual(self.ctl.state()["settings"]["alerts"]["enabled"], False)
        self.assertFalse(os.path.exists(app_core.config_path()) and "alerts" in open(app_core.config_path()).read())

    def test_save_validates_and_persists_only_on_save(self):
        self.ctl.config.pop("alerts", None)
        with self.assertRaises(ValueError):
            self.ctl.save_alerts({"enabled": True})                       # no address yet
        self.assertNotIn("alerts", self.ctl.config)
        with self.assertRaises(ValueError):
            self.ctl.save_alerts({"webhook_url": "ftp://x"})
        saved = self.ctl.save_alerts({"enabled": True, "webhook_url": URL, "storm_count": 4})
        self.assertEqual((saved["enabled"], saved["webhook_url"], saved["storm_count"]), (True, URL, 4))
        with open(app_core.config_path(), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["alerts"]["storm_count"], 4)
        self.assertNotIn("very-secret-id", "\n".join(self.ctl.logs))
        self.ctl.save_alerts({"enabled": False})
        self.assertEqual(self.ctl.state()["settings"]["alerts"]["enabled"], False)

    def test_send_test_alert_through_the_controller(self):
        calls = []
        self.ctl.alerts.post = lambda url, body, timeout: calls.append((url, json.loads(body))) or (True, "HTTP 200")
        self.assertEqual(self.ctl.send_test_alert({"webhook_url": "http://hook.example/x"}), {"ok": True, "message": "HTTP 200"})
        self.assertEqual(calls[0][0], "http://hook.example/x")
        self.assertEqual(calls[0][1]["event"], "test")
        self.assertEqual(calls[0][1]["host"], __import__("socket").gethostname())

    def test_http_endpoints_need_the_token_and_work(self):
        ctl = self.ctl
        ctl.alerts.post = lambda url, body, timeout: (True, "HTTP 200")
        token = "t" * 40
        ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.remote = ctl, token, False
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        ui_server.Handler.httpd, ui_server.Handler.port = httpd, httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        def post(path, body, auth=True):
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            headers = {"Content-Type": "application/json", "Host": f"127.0.0.1:{httpd.server_address[1]}"}
            if auth:
                headers["X-Auth-Token"] = token
            conn.request("POST", path, json.dumps(body), headers)
            response = conn.getresponse()
            data = response.read()
            conn.close()
            return response.status, json.loads(data or b"{}")
        self.assertEqual(post("/api/alerts/test", {}, auth=False)[0], 401)
        self.assertEqual(post("/api/alerts/save", {"webhook_url": "x"}, auth=False)[0], 401)
        status, body = post("/api/alerts/test", {"webhook_url": "http://hook.example/x"})
        self.assertEqual((status, body["ok"]), (200, True))
        self.assertEqual(post("/api/alerts/save", {"webhook_url": "gopher://x"})[0], 400)
        status, body = post("/api/alerts/save", {"enabled": True, "webhook_url": URL})
        self.assertEqual((status, body["enabled"]), (200, True))


if __name__ == "__main__":
    unittest.main()
