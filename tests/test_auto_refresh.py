"""Auto-refresh watchdog: settings / back-compat defaults, back-off schedule, frozen-frame detector, reload triggers.

First drafts of the settings / back-off / detector cases came from aiserver (qwen2.5-coder:14b); reviewed, fixed and extended.
Fake clock only: no browser, no sockets, no sleeping.
"""
import os
import sys
import unittest
from copy import deepcopy

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT]
import auto_refresh as ar

def solid(v):
    return b"T" + bytes([v]) * 2304

class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s

class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(ar.settings_from_spec({}), ar.DEFAULTS)
        self.assertEqual(ar.settings_from_spec(None), ar.DEFAULTS)
        self.assertEqual(ar.settings_from_spec("not a dict"), ar.DEFAULTS)

    def test_stored_keys(self):
        spec = {"auto_refresh_crash": False, "auto_refresh_frozen": True, "auto_refresh_timed": True}
        result = ar.settings_from_spec(spec)
        self.assertEqual(result["auto_refresh_crash"], False)
        self.assertEqual(result["auto_refresh_frozen"], True)
        self.assertEqual(result["auto_refresh_timed"], True)

    def test_garbage_values(self):
        spec = {
            "auto_refresh_crash": "True",
            "auto_refresh_frozen": "yes",
            "auto_refresh_timed": 60,
            "auto_refresh_frozen_minutes": 0,
            "auto_refresh_timed_minutes": 1441,
            "auto_refresh_timed_minutes_float": 2.5,
            "auto_refresh_timed_minutes_str": "abc"
        }
        result = ar.settings_from_spec(spec)
        self.assertEqual(result["auto_refresh_crash"], ar.DEFAULTS["auto_refresh_crash"])
        self.assertEqual(result["auto_refresh_frozen"], ar.DEFAULTS["auto_refresh_frozen"])
        self.assertEqual(result["auto_refresh_timed"], ar.DEFAULTS["auto_refresh_timed"])
        self.assertEqual(result["auto_refresh_frozen_minutes"], ar.DEFAULTS["auto_refresh_frozen_minutes"])
        self.assertEqual(result["auto_refresh_timed_minutes"], ar.DEFAULTS["auto_refresh_timed_minutes"])

    def test_digit_strings_and_whole_floats(self):
        spec = {
            "auto_refresh_frozen_minutes": "15",
            "auto_refresh_timed_minutes": 30.0
        }
        result = ar.settings_from_spec(spec)
        self.assertEqual(result["auto_refresh_frozen_minutes"], 15)
        self.assertEqual(result["auto_refresh_timed_minutes"], 30)

    def test_no_mutation(self):
        spec = {"auto_refresh_crash": False}
        original = deepcopy(spec)
        ar.settings_from_spec(spec)
        self.assertEqual(spec, original)

    def test_defaults_values(self):
        self.assertEqual(ar.DEFAULTS["auto_refresh_crash"], True)
        self.assertEqual(ar.DEFAULTS["auto_refresh_frozen"], False)
        self.assertEqual(ar.DEFAULTS["auto_refresh_frozen_minutes"], 10)
        self.assertEqual(ar.DEFAULTS["auto_refresh_timed"], False)
        self.assertEqual(ar.DEFAULTS["auto_refresh_timed_minutes"], 60)

class CleanTests(unittest.TestCase):
    def test_empty_body(self):
        self.assertEqual(ar.clean_settings({}), {})

    def test_only_present_keys(self):
        body = {"auto_refresh_crash": True, "auto_refresh_frozen": False}
        self.assertEqual(ar.clean_settings(body), body)

    def test_bad_minutes(self):
        with self.assertRaises(ValueError) as cm:
            ar.clean_settings({"auto_refresh_frozen_minutes": "abc"})
        self.assertIn("Frozen-picture", str(cm.exception))

        with self.assertRaises(ValueError) as cm:
            ar.clean_settings({"auto_refresh_timed_minutes": 0})
        self.assertIn("Timed-refresh", str(cm.exception))

    def test_bool_minutes_rejected(self):
        with self.assertRaises(ValueError) as cm:
            ar.clean_settings({"auto_refresh_frozen_minutes": True})
        self.assertIn("Frozen-picture", str(cm.exception))

    def test_zero_and_1441_rejected(self):
        with self.assertRaises(ValueError) as cm:
            ar.clean_settings({"auto_refresh_frozen_minutes": 0})
        self.assertIn("Frozen-picture", str(cm.exception))

        with self.assertRaises(ValueError) as cm:
            ar.clean_settings({"auto_refresh_timed_minutes": 1441})
        self.assertIn("Timed-refresh", str(cm.exception))

    def test_1_and_1440_accepted(self):
        self.assertEqual(ar.clean_settings({"auto_refresh_frozen_minutes": 1})["auto_refresh_frozen_minutes"], 1)
        self.assertEqual(ar.clean_settings({"auto_refresh_timed_minutes": 1440})["auto_refresh_timed_minutes"], 1440)

    def test_non_dict_body(self):
        self.assertEqual(ar.clean_settings("not a dict"), {})

    def test_legacy_camera_body(self):
        self.assertEqual(ar.clean_settings({"name": "camera", "url": "http://example.com"}), {})

class BackoffTests(unittest.TestCase):
    def setUp(self):
        self.backoff = ar.Backoff()

    def test_first_attempt_ready(self):
        self.assertTrue(self.backoff.ready(0.0))

    def test_schedule_delays(self):
        delays = [10, 30, 60, 300, 300, 300]
        now = 0.0
        for delay in delays:
            self.assertEqual(self.backoff.record_attempt(now), delay)
            now += delay

    def test_not_ready_before_next_allowed(self):
        self.backoff.record_attempt(0.0)
        self.assertFalse(self.backoff.ready(5.0))

    def test_ready_at_next_allowed(self):
        self.backoff.record_attempt(0.0)
        self.assertTrue(self.backoff.ready(10.0))

    def test_note_healthy_resets(self):
        self.backoff.record_attempt(0.0)
        self.backoff.note_healthy(120.0)
        self.assertTrue(self.backoff.ready(0.0))

    def test_note_healthy_no_reset(self):
        self.backoff.record_attempt(0.0)
        self.backoff.note_healthy(119.0)
        self.assertFalse(self.backoff.ready(0.0))

    def test_reset(self):
        self.backoff.record_attempt(0.0)
        self.backoff.reset()
        self.assertTrue(self.backoff.ready(0.0))

class SignatureTests(unittest.TestCase):
    def test_signatures_differ_equal(self):
        self.assertFalse(ar.signatures_differ(solid(128), solid(128)))

    def test_signatures_differ_small_diff(self):
        self.assertFalse(ar.signatures_differ(solid(128), solid(133)))

    def test_signatures_differ_large_diff(self):
        self.assertTrue(ar.signatures_differ(solid(128), solid(135)))

    def test_signatures_differ_empty(self):
        self.assertFalse(ar.signatures_differ(b"", b""))

    def test_signatures_differ_different_hash(self):
        self.assertTrue(ar.signatures_differ(b"H" + b"12345678", b"H" + b"87654321"))
        self.assertFalse(ar.signatures_differ(b"H" + b"12345678", b"H" + b"12345678"))

    def test_frame_signature_empty(self):
        self.assertEqual(ar.frame_signature(b""), b"")

class FrozenDetectorTests(unittest.TestCase):
    def setUp(self):
        self.detector = ar.FrozenDetector(10)

    def test_not_frozen_before_observation(self):
        self.assertFalse(self.detector.is_frozen(0.0))

    def test_frozen_after_10_minutes(self):
        for t in range(600):
            self.detector.observe(solid(128), t)
        self.assertFalse(self.detector.is_frozen(599))
        self.assertTrue(self.detector.is_frozen(600))

    def test_restart_window_on_change(self):
        for t in range(300):
            self.detector.observe(solid(128), t)
        self.detector.observe(solid(129), 300)
        for t in range(301, 600):
            self.detector.observe(solid(129), t)
        self.assertFalse(self.detector.is_frozen(599))
        self.assertTrue(self.detector.is_frozen(600))

    def test_ignore_empty_signature(self):
        for t in range(600):
            self.detector.observe(b"", t)
        self.assertFalse(self.detector.is_frozen(600))

    def test_reset(self):
        for t in range(600):
            self.detector.observe(solid(128), t)
        self.detector.reset()
        self.assertFalse(self.detector.is_frozen(600))

    def test_set_minutes(self):
        self.detector.set_minutes(5)
        self.assertEqual(self.detector.minutes, 5)

class WatchdogTests(unittest.TestCase):
    """Reload trigger logic with a fake clock; frames are fed the way camera.py feeds them."""

    def make(self, **overrides):
        settings = ar.settings_from_spec(overrides)
        self.clock = FakeClock()
        self.wd = ar.Watchdog(settings, clock=self.clock)
        self.wd.mark_started(0.0)
        return self.wd

    def frame(self, at, sig=None):
        """A fresh screenshot at time 'at'; sampled like camera._watch_frame does."""
        self.wd.note_frame(at)
        if self.wd.want_sample(at):
            self.wd.note_sample(sig if sig is not None else solid(100), at)

    def run_static(self, until, step=3.0, start=0.0):
        t = start
        while t <= until:
            self.frame(t)
            t += step
        return t

    def test_everything_off_never_fires(self):
        w = self.make(auto_refresh_crash=False)
        w.note_crash()
        self.assertIsNone(w.evaluate(3600 * 5))

    def test_crash_flag_reloads_then_backs_off(self):
        w = self.make()
        self.frame(1.0)
        w.note_crash()
        self.assertEqual(w.evaluate(2.0), (ar.REASON_CRASH, "reload"))
        self.assertEqual(w.record_attempt(2.0), 10)
        w.mark_reloaded(ar.REASON_CRASH, 2.0)
        self.assertEqual(w.refresh_count, 1)
        self.frame(3.0)
        w.note_crash()                               # crashes again at once
        self.assertIsNone(w.evaluate(11.9))          # still inside the 10 s back-off
        self.assertEqual(w.evaluate(12.0), (ar.REASON_CRASH, "reload"))
        self.assertEqual(w.record_attempt(12.0), 30)
        w.mark_reloaded(ar.REASON_CRASH, 12.0)
        self.frame(13.0)
        w.note_crash()
        self.assertIsNone(w.evaluate(41.9))
        self.assertEqual(w.evaluate(42.0), (ar.REASON_CRASH, "reload"))

    def test_backoff_forgotten_after_two_healthy_minutes(self):
        w = self.make()
        w.note_crash()
        w.record_attempt(1.0)
        w.mark_reloaded(ar.REASON_CRASH, 1.0)
        for t in range(2, 130, 2):
            self.frame(float(t))
        w.note_crash()
        self.assertEqual(w.evaluate(130.0), (ar.REASON_CRASH, "reload"))
        self.assertEqual(w.record_attempt(130.0), 10)    # the schedule started over

    def test_silent_page_is_probed_then_reloaded(self):
        w = self.make()
        self.frame(0.0)
        self.assertIsNone(w.evaluate(19.9))
        self.assertEqual(w.evaluate(20.0), (ar.REASON_HUNG, "probe"))
        w.note_probe(20.0)                             # the page still answered
        self.assertIsNone(w.evaluate(39.9))
        self.assertEqual(w.evaluate(40.0), (ar.REASON_HUNG, "probe"))
        w.note_probe(40.0)
        self.assertEqual(w.evaluate(120.0), (ar.REASON_NO_PICTURE, "reload"))

    def test_steady_frames_never_probe(self):
        w = self.make()
        self.run_static(600)
        self.assertIsNone(w.evaluate(600.0))

    def test_never_loaded_page_is_probed_from_start(self):
        w = self.make()
        self.assertEqual(w.evaluate(20.0), (ar.REASON_HUNG, "probe"))

    def test_frozen_is_off_by_default(self):
        w = self.make()
        self.assertFalse(w.want_sample(0.0))
        self.run_static(3600)
        self.assertIsNone(w.evaluate(3600.0))

    def test_frozen_fires_at_the_threshold(self):
        w = self.make(auto_refresh_frozen=True)
        self.assertTrue(w.want_sample(0.0))
        self.frame(0.0)
        self.assertFalse(w.want_sample(2.9))
        self.assertTrue(w.want_sample(3.0))
        self.run_static(597.0, start=3.0)
        self.assertIsNone(w.evaluate(599.0))
        self.frame(600.0)
        self.assertEqual(w.evaluate(600.0), ("picture frozen for 10 min", "reload"))

    def test_frozen_minutes_setting(self):
        w = self.make(auto_refresh_frozen=True, auto_refresh_frozen_minutes=2)
        self.run_static(119.0)
        self.assertIsNone(w.evaluate(119.0))
        self.frame(120.0)
        self.assertEqual(w.evaluate(120.0), ("picture frozen for 2 min", "reload"))

    def test_movement_keeps_resetting_the_frozen_clock(self):
        w = self.make(auto_refresh_frozen=True)
        for step in range(0, 3600, 3):
            self.frame(float(step), solid(100 if (step // 300) % 2 else 140))   # flips every 5 minutes
        self.assertIsNone(w.evaluate(3599.0))

    def test_tiny_noise_is_not_movement(self):
        w = self.make(auto_refresh_frozen=True)
        for step in range(0, 600, 3):
            self.frame(float(step), solid(100 + (step % 2)))
        self.frame(600.0, solid(100))
        self.assertEqual(w.evaluate(600.0)[1], "reload")

    def test_frozen_needs_a_frame_after_the_reload(self):
        w = self.make(auto_refresh_frozen=True, auto_refresh_crash=False)
        self.run_static(600.0)
        w.mark_reloaded("x", 600.0)
        w.detector.observe(solid(1), 600.0)            # a stale sample, but no fresh frame since the reload
        self.assertIsNone(w.evaluate(1300.0))
        self.run_static(1500.0, start=1300.0)
        self.assertEqual(w.evaluate(1900.0)[1], "reload")

    def test_frozen_restarts_after_reload(self):
        w = self.make(auto_refresh_frozen=True)
        self.run_static(600.0)
        self.assertEqual(w.evaluate(600.0)[1], "reload")
        w.mark_reloaded("frozen", 600.0)
        self.run_static(1200.0, start=603.0)     # the first fresh frame after the reload (603 s) starts the 10 minutes
        self.assertIsNone(w.evaluate(1200.0))
        self.frame(1203.0)
        self.assertEqual(w.evaluate(1203.0)[1], "reload")

    def test_errored_camera_never_counts_as_frozen(self):
        """In an error / permission state no screenshots arrive, so no frames are sampled and nothing is 'frozen'."""
        w = self.make(auto_refresh_frozen=True, auto_refresh_crash=False)
        self.frame(0.0)
        self.assertIsNone(w.evaluate(599.0))
        self.assertEqual(w.detector.frozen_for(599.0), 599.0)   # the detector alone would say so ...
        # ... but evaluate() is only consulted for a running camera (camera._webpage_loop), and a fresh frame is required
        w.mark_started(600.0)
        self.assertIsNone(w.evaluate(5000.0))

    def test_timer_schedule(self):
        w = self.make(auto_refresh_timed=True)
        self.run_static(3597.0)
        self.assertIsNone(w.evaluate(3599.9))
        self.frame(3600.0, solid(200))
        self.assertEqual(w.evaluate(3600.0), ("timed refresh (every 60 min)", "reload"))
        w.mark_reloaded("timed", 3600.0)
        self.run_static(3700.0, start=3601.0)
        self.assertIsNone(w.evaluate(3700.0))
        self.run_static(7197.0, start=3703.0)
        self.assertIsNone(w.evaluate(7199.9))
        self.frame(7200.0)
        self.assertEqual(w.evaluate(7200.0)[1], "reload")

    def test_timer_minutes_setting_and_off(self):
        w = self.make(auto_refresh_timed=True, auto_refresh_timed_minutes=5)
        self.run_static(299.0)
        self.assertIsNone(w.evaluate(299.0))
        self.frame(300.0, solid(10))
        self.assertEqual(w.evaluate(300.0), ("timed refresh (every 5 min)", "reload"))
        off = self.make()
        self.run_static(7200.0)
        self.assertIsNone(off.evaluate(7200.0))

    def test_crash_beats_timer(self):
        w = self.make(auto_refresh_timed=True)
        self.run_static(3600.0)
        w.note_crash()
        self.assertEqual(w.evaluate(3601.0)[0], ar.REASON_CRASH)

    def test_configure_live_keeps_counts(self):
        w = self.make()
        w.mark_reloaded("one", 5.0, wall=1234.5)
        w.configure(ar.settings_from_spec({"auto_refresh_timed": True, "auto_refresh_timed_minutes": 2}))
        self.assertEqual(w.status(), {"count": 1, "last_reason": "one", "last_at": 1234.5})
        self.run_static(120.0, start=5.0)
        self.assertEqual(w.evaluate(125.0)[1], "reload")

    def test_mark_started_counts_nothing(self):
        w = self.make()
        w.mark_started(10.0)
        self.assertEqual(w.status(), {"count": 0, "last_reason": "", "last_at": None})

    def test_settings_dict_is_copied(self):
        settings = ar.settings_from_spec({})
        w = ar.Watchdog(settings, clock=FakeClock())
        settings["auto_refresh_crash"] = False
        self.assertTrue(w.settings["auto_refresh_crash"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
