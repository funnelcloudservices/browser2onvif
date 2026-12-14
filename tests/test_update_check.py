"""In-app update check: version order, which release / asset, skip, quiet errors, 12 h schedule (fake clock + fake HTTP)."""
import email.message
import os
import socket
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-updchk-")

import platform_compat  # noqa: E402
import ui_server  # noqa: E402
import updater  # noqa: E402

GH = "https://github.com/funnelcloudservices/browser2onvif/releases/download/"


def release(tag, prerelease=False, draft=False):
    names = ["Browser2ONVIF-%s-macos.dmg" % tag, "Browser2ONVIF-%s-macos.dmg.sha256" % tag,
             "Browser2ONVIF-%s-windows-setup.exe" % tag, "Browser2ONVIF-%s-windows-setup.exe.sha256" % tag]
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "body": "notes", "published_at": "2026-12-01T00:00:00Z",
            "html_url": "https://github.com/funnelcloudservices/browser2onvif/releases/tag/" + tag,
            "assets": [{"name": n, "browser_download_url": GH + tag + "/" + n} for n in names]}


class FakeFeed:
    """Stands in for fetch_json: answers by URL and records what was asked."""

    def __init__(self, latest, listing):
        self.latest, self.listing, self.urls = latest, listing, []

    def __call__(self, url, allow_private=False):
        self.urls.append(url)
        return self.listing if url == updater.PRERELEASE_FEED_URL else self.latest


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class VersionOrder(unittest.TestCase):
    def test_prerelease_ordering(self):
        chain = ["2.0.0-alpha.13", "2.0.0-alpha.14", "2.0.0-beta.1", "2.0.0", "2.0.1", "2.1.0-alpha.1", "2.1.0"]
        for a, b in zip(chain, chain[1:]):
            self.assertLess(updater.compare_versions(a, b), 0, (a, b))
            self.assertGreater(updater.compare_versions(b, a), 0, (b, a))
        self.assertEqual(updater.compare_versions("v2.0.0", "2.0.0"), 0)
        self.assertLess(updater.compare_versions("2.0.0-alpha.2", "2.0.0-alpha.10"), 0)  # numeric, not text

    def test_is_newer(self):
        self.assertTrue(updater.is_newer_version("2.0.0", "2.0.0-beta.1"))
        self.assertFalse(updater.is_newer_version("2.0.0-beta.1", "2.0.0"))


class WhichRelease(unittest.TestCase):
    def setUp(self):
        listing = [release("v2.1.0-beta.1", prerelease=True), release("v2.2.0-alpha.1", prerelease=True, draft=True), release("v2.0.1")]
        self.feed = FakeFeed(release("v2.0.1"), listing)
        p = mock.patch.object(updater, "fetch_json", self.feed)
        p.start(); self.addCleanup(p.stop)
        p3 = mock.patch.object(updater, "fetch_sha256", lambda url, allow_private=False: "a" * 64)   # no real network
        p3.start(); self.addCleanup(p3.stop)
        p2 = mock.patch.object(platform_compat, "installer_extension", lambda: ".dmg")
        p2.start(); self.addCleanup(p2.stop)

    def test_latest_by_default(self):
        r = updater.check_for_update("", "2.0.0")
        self.assertEqual(self.feed.urls, [updater.DEFAULT_FEED_URL])
        self.assertEqual((r["status"], r["latest_version"]), ("update_available", "2.0.1"))
        self.assertTrue(r["release_page_url"].endswith("/tag/v2.0.1"))

    def test_include_prereleases_opt_in(self):
        r = updater.check_for_update("", "2.0.0", include_prereleases=True)
        self.assertEqual(self.feed.urls, [updater.PRERELEASE_FEED_URL])
        self.assertEqual(r["latest_version"], "2.1.0-beta.1")   # highest non-draft version wins

    def test_prerelease_build_follows_prereleases(self):
        r = updater.check_for_update("", "2.0.0-alpha.14")
        self.assertEqual(r["latest_version"], "2.1.0-beta.1")

    def test_up_to_date(self):
        self.assertEqual(updater.check_for_update("", "2.0.1")["status"], "up_to_date")

    def test_mac_asset(self):
        r = updater.check_for_update("", "2.0.0")
        self.assertEqual(r["asset_name"], "Browser2ONVIF-v2.0.1-macos.dmg")
        self.assertTrue(r["download_url"].endswith(".dmg"))

    def test_windows_asset(self):
        with mock.patch.object(platform_compat, "installer_extension", lambda: ".exe"):
            r = updater.check_for_update("", "2.0.0")
        self.assertEqual(r["asset_name"], "Browser2ONVIF-v2.0.1-windows-setup.exe")

    def test_docker_note(self):
        info = updater.docker_update_info("v2.0.1")
        self.assertTrue(info["image"].endswith(":2.0.1"))


class SkipLogic(unittest.TestCase):
    def view(self, skipped, latest):
        fake = types.SimpleNamespace(config={"skipped_version": skipped})
        return ui_server.Controller._update_view(fake, {"status": "update_available", "latest_version": latest})

    def test_skip(self):
        self.assertTrue(self.view("2.0.1", "2.0.1")["skipped"])
        self.assertFalse(self.view("2.0.1", "2.0.2")["skipped"], "a newer release than the skipped one shows again")
        self.assertFalse(self.view("", "2.0.1")["skipped"])

    def test_skip_saved_only_via_settings(self):
        cfg = {"cameras": []}
        updater.apply_settings(cfg, updater.clean_settings({"skipped_version": "v2.0.1"}))
        self.assertEqual(cfg, {"cameras": [], "skipped_version": "2.0.1"})


def http_error(code, headers=None):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(updater.DEFAULT_FEED_URL, code, "x", msg, None)


class QuietErrors(unittest.TestCase):
    def check_with(self, exc):
        opener = mock.Mock(); opener.open.side_effect = exc
        with mock.patch.object(updater, "_opener", lambda allow_private: opener):
            return updater.check_for_update("", "2.0.0")

    def test_rate_limit_retry_after(self):
        r = self.check_with(http_error(429, {"Retry-After": "120"}))
        self.assertEqual((r["status"], r["rate_limited"], r["retry_after"]), ("error", True, 120))

    def test_rate_limit_reset_header(self):
        with mock.patch.object(updater.time, "time", lambda: 1_000_000.0):
            r = self.check_with(http_error(403, {"X-RateLimit-Reset": "1003600"}))
        self.assertEqual(r["retry_after"], 3600)
        self.assertIn("limiting", r["message"])

    def test_rate_limit_without_headers(self):
        self.assertIsNone(self.check_with(http_error(403))["retry_after"])

    def test_timeout_and_offline(self):
        self.assertEqual(self.check_with(socket.timeout())["status"], "error")
        r = self.check_with(urllib.error.URLError(OSError("down")))
        self.assertEqual(r["status"], "error"); self.assertIn("internet", r["message"])

    def test_server_error(self):
        self.assertIn("HTTP 500", self.check_with(http_error(500))["message"])

    def test_retry_after_parsing(self):
        f = updater.retry_after_seconds
        self.assertEqual(f({"Retry-After": "30"}, 0), 30)
        self.assertIsNone(f({"Retry-After": "soon"}, 0))
        self.assertIsNone(f({"X-RateLimit-Reset": "5"}, 10))   # already passed
        self.assertIsNone(f({}, 0))


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.s = updater.UpdateScheduler(clock=self.clock)

    def test_launch_then_every_12h(self):
        self.assertTrue(self.s.due(True))
        self.assertFalse(self.s.due(False), "auto-check off -> never due")
        self.assertIsNone(self.s.record({"status": "up_to_date"}))
        self.clock.t += 12 * 3600 - 1
        self.assertFalse(self.s.due(True))
        self.clock.t += 1
        self.assertTrue(self.s.due(True))

    def test_first_delay(self):
        s = updater.UpdateScheduler(clock=self.clock, first_delay=20)
        self.assertFalse(s.due(True)); self.clock.t += 20; self.assertTrue(s.due(True))

    def test_error_backoff_and_quiet_log(self):
        err = {"status": "error", "message": "Could not reach the update server."}
        self.assertEqual(self.s.record(err), err["message"])      # first failure is logged
        self.assertEqual(self.s.next_due, self.clock.t + 3600)
        self.assertIsNone(self.s.record(err))                     # the same failure again stays quiet
        self.assertEqual(self.s.next_due, self.clock.t + 7200)
        for _ in range(10):
            self.s.record(err)
        self.assertEqual(self.s.next_due, self.clock.t + 12 * 3600)   # capped at the normal interval
        self.s.record({"status": "update_available"})
        self.assertEqual((self.s.failures, self.s.next_due), (0, self.clock.t + 12 * 3600))
        self.assertEqual(self.s.record(err), err["message"])      # logged again after a success

    def test_retry_after_honoured(self):
        self.s.record({"status": "error", "message": "limit", "retry_after": 5 * 3600})
        self.assertEqual(self.s.next_due, self.clock.t + 5 * 3600)
        self.s.record({"status": "error", "message": "limit", "retry_after": 10 ** 9})
        self.assertEqual(self.s.next_due, self.clock.t + 12 * 3600)

    def test_controller_loop_never_writes_config(self):
        feed = FakeFeed(release("v2.0.1"), [])
        cfg = {"cameras": [], "auto_check_updates": True}
        saves = []
        fake = types.SimpleNamespace(
            closed=False, config=cfg, lock=__import__("threading").RLock(), update_state_lock=__import__("threading").RLock(),
            update_check_lock=__import__("threading").Lock(), update_result=None, last_update_check=0.0,
            update_scheduler=updater.UpdateScheduler(clock=self.clock), log=lambda m: None, publish=lambda *a, **k: None, save=lambda: saves.append(1))
        fake._update_view = lambda r: ui_server.Controller._update_view(fake, r)
        fake.check_updates = lambda automatic=False: ui_server.Controller.check_updates(fake, automatic)
        with mock.patch.object(updater, "fetch_json", feed), mock.patch.object(updater, "get_current_version", lambda *a, **k: "2.0.0"), \
                mock.patch.object(updater, "fetch_sha256", lambda url, allow_private=False: "a" * 64):
            first = ui_server.Controller.auto_check_updates(fake)
            again = ui_server.Controller.auto_check_updates(fake)
            self.clock.t += 12 * 3600
            third = ui_server.Controller.auto_check_updates(fake)
        self.assertEqual(first["status"], "update_available")
        self.assertIsNone(again)
        self.assertIsNotNone(third)
        self.assertEqual(saves, []); self.assertEqual(cfg, {"cameras": [], "auto_check_updates": True})


class Defaults(unittest.TestCase):
    def test_env_and_docker_default(self):
        with mock.patch.object(platform_compat, "linux_runtime", lambda: False):
            self.assertTrue(updater.auto_check_default({}))
            self.assertFalse(updater.auto_check_default({"B2O_UPDATE_CHECK": "0"}))
        with mock.patch.object(platform_compat, "linux_runtime", lambda: True):
            self.assertFalse(updater.auto_check_default({}), "Docker: off unless configured")
            self.assertTrue(updater.auto_check_default({"B2O_UPDATE_CHECK": "on"}))
            with mock.patch.dict(os.environ, {"B2O_UPDATE_CHECK": ""}):
                self.assertTrue(updater.settings_from_config({"auto_check_updates": True})["auto_check_updates"], "a saved choice wins")

    def test_include_prereleases_setting(self):
        self.assertFalse(updater.settings_from_config({})["include_prereleases"])
        self.assertEqual(updater.clean_settings({"include_prereleases": True}), {"include_prereleases": True})
        with self.assertRaises(ValueError):
            updater.clean_settings({"include_prereleases": "yes"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
