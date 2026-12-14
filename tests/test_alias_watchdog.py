#!/usr/bin/env python3
"""Dedicated address watchdog (alias_watchdog.py), netutil.missing_aliases and the CameraRuntime offline / resume
hooks. Fakes only: a fake clock and fake runtimes, check_aliases() is called directly, nothing sleeps or touches the network.

    python3 tests/test_alias_watchdog.py
"""
import os, sys, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-aliaswd-")
sys.path[:0] = [ROOT]
import alias_watchdog, camera, netutil  # noqa: E402
from alias_watchdog import AliasWatchdog, DETAIL_READDING, DETAIL_REOPEN  # noqa: E402

SPEC = {"id": "aaaaaaaa-1111-2222-3333-444444444444", "name": "Scanner", "url": "https://example.com/"}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeRuntime:
    def __init__(self, name, ip, iface="en0", owns=True, state="running"):
        self.name, self.advertised_ip, self.alias_iface, self.owns_alias, self.state = name, ip, iface, owns, state
        self.address_lost, self.stop_requested, self.detail = False, False, ""
        self.resume_ok = True

    def go_offline_for_address(self, discovery, detail):
        self.address_lost, self.state, self.detail = True, "error", detail

    def set_address_detail(self, detail):
        self.detail = detail

    def resume_after_address_lost(self, discovery):
        if not self.resume_ok:
            return False
        self.address_lost, self.state, self.detail = False, "running", ""
        return True


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.on_iface = {"en0": ["10.0.0.67", "10.0.0.200", "10.0.0.201", "10.0.0.202"]}
        self.logs, self.clock = [], Clock()
        self.cams = {c.name: c for c in (FakeRuntime("A", "10.0.0.200"), FakeRuntime("B", "10.0.0.201"),
                                         FakeRuntime("C", "10.0.0.202"))}
        self.adds = []
        self.add_result = (True, "")
        self.watchdog = AliasWatchdog(lambda: dict(self.cams), mock.Mock(), self.logs.append, clock=self.clock)
        # Patch where the watchdog looks the names up (alias_watchdog.netutil), not where they are defined.
        patches = [mock.patch("alias_watchdog.netutil.current_addresses", side_effect=lambda i: list(self.on_iface.get(i, []))),
                   mock.patch("alias_watchdog.netutil.add_aliases", side_effect=self._add),
                   mock.patch("alias_watchdog.netutil.subnet_mask", return_value="255.255.255.0")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _add(self, iface, addresses, netmask):
        self.adds.append((iface, list(addresses), netmask))
        if self.add_result[0]:
            self.on_iface[iface] = sorted(set(self.on_iface[iface]) | set(addresses))
        return self.add_result

    def drop(self, *ips):
        self.on_iface["en0"] = [ip for ip in self.on_iface["en0"] if ip not in ips]

    def test_nothing_missing_does_nothing(self):
        self.watchdog.check_aliases()
        self.assertEqual((self.adds, self.logs), ([], []))
        self.assertTrue(all(not c.address_lost for c in self.cams.values()))

    def test_missing_address_logs_goes_offline_and_is_re_added_once(self):
        self.drop("10.0.0.200")
        self.watchdog.check_aliases()
        self.assertIn("Dedicated address 10.0.0.200 for A disappeared from en0", self.logs)
        self.assertEqual(self.adds, [("en0", ["10.0.0.200"], "255.255.255.0")])
        # The re-add worked in the same pass, so the camera is already back.
        self.assertFalse(self.cams["A"].address_lost)
        self.assertEqual(self.cams["A"].state, "running")
        self.assertTrue(any("is back on en0" in line for line in self.logs))

    def test_all_missing_addresses_share_one_add_call(self):
        self.drop("10.0.0.200", "10.0.0.202")
        self.watchdog.check_aliases()
        self.assertEqual(self.adds, [("en0", ["10.0.0.200", "10.0.0.202"], "255.255.255.0")])
        self.assertFalse(self.cams["B"].address_lost)

    def test_failed_re_add_keeps_camera_offline_and_waits_ten_minutes(self):
        self.add_result = (False, "administrator approval failed")
        self.drop("10.0.0.201")
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 1)
        self.assertTrue(self.cams["B"].address_lost)
        self.assertEqual((self.cams["B"].state, self.cams["B"].detail), ("error", DETAIL_REOPEN))
        self.assertTrue(any("Could not re-add dedicated addresses 10.0.0.201 to en0" in line for line in self.logs))
        self.clock.t += 599
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 1)                      # still inside the 10 minute window
        self.assertEqual(self.cams["B"].detail, DETAIL_REOPEN)
        self.clock.t += 2
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 2)                      # window over: one more attempt
        self.add_result = (True, "")
        self.clock.t += 601
        self.watchdog.check_aliases()
        self.assertFalse(self.cams["B"].address_lost)

    def test_second_loss_inside_window_is_not_re_added_until_it_ends(self):
        self.drop("10.0.0.200")
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 1)
        self.clock.t += 60
        self.drop("10.0.0.201")
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 1)                      # at most one prompt per interface per 10 minutes
        self.assertTrue(self.cams["B"].address_lost)
        self.assertEqual(self.cams["B"].detail, DETAIL_REOPEN)
        self.clock.t += 600
        self.watchdog.check_aliases()
        self.assertEqual(self.adds[-1], ("en0", ["10.0.0.201"], "255.255.255.0"))
        self.assertFalse(self.cams["B"].address_lost)

    def test_address_restored_by_something_else_resumes_without_an_add(self):
        self.add_result = (False, "declined")
        self.drop("10.0.0.200")
        self.watchdog.check_aliases()
        self.assertTrue(self.cams["A"].address_lost)
        self.on_iface["en0"].append("10.0.0.200")
        self.clock.t += 30
        self.watchdog.check_aliases()
        self.assertEqual(len(self.adds), 1)
        self.assertFalse(self.cams["A"].address_lost)
        self.assertTrue(any("for A is back on en0; bringing the camera online" in line for line in self.logs))

    def test_resume_failure_is_retried_on_the_next_pass(self):
        self.add_result = (False, "declined")
        self.drop("10.0.0.200")
        self.watchdog.check_aliases()
        self.on_iface["en0"].append("10.0.0.200")
        self.cams["A"].resume_ok = False
        self.watchdog.check_aliases()
        self.assertTrue(self.cams["A"].address_lost)
        self.cams["A"].resume_ok = True
        self.watchdog.check_aliases()
        self.assertFalse(self.cams["A"].address_lost)

    def test_shared_ip_stopped_and_unreadable_interface_are_ignored(self):
        self.cams["A"].owns_alias = False
        self.cams["B"].stop_requested = True
        self.cams["C"].state = "stopped"
        self.on_iface["en0"] = []
        self.watchdog.check_aliases()
        self.assertEqual((self.adds, self.logs), ([], []))
        self.assertFalse(any(c.address_lost for c in self.cams.values()))

    def test_a_stopped_lost_camera_is_not_resumed(self):
        self.add_result = (False, "declined")
        self.drop("10.0.0.200")
        self.watchdog.check_aliases()
        self.cams["A"].stop_requested = True
        self.on_iface["en0"].append("10.0.0.200")
        self.watchdog.check_aliases()
        self.assertTrue(self.cams["A"].address_lost)

    def test_each_interface_gets_its_own_add_call_and_window(self):
        self.cams["C"].alias_iface = "en1"
        self.on_iface = {"en0": ["10.0.0.67"], "en1": []}
        self.watchdog.check_aliases()
        self.assertEqual(sorted((i, tuple(a)) for i, a, _ in self.adds),
                         [("en0", ("10.0.0.200", "10.0.0.201")), ("en1", ("10.0.0.202",))])

    def test_an_error_in_one_interface_does_not_stop_the_others(self):
        self.cams["C"].alias_iface = "en1"
        self.on_iface = {"en0": [], "en1": []}
        original = self._add

        def flaky(iface, addresses, netmask):
            if iface == "en0":
                raise RuntimeError("boom")
            return original(iface, addresses, netmask)
        with mock.patch("alias_watchdog.netutil.add_aliases", side_effect=flaky):
            self.watchdog.check_aliases()
        self.assertTrue(any("could not check en0: boom" in line for line in self.logs))
        self.assertFalse(self.cams["C"].address_lost)

    def test_run_loop_checks_each_interval_and_stops_on_event(self):
        calls = []

        class Stop:
            def __init__(self):
                self.waits = []

            def wait(self, timeout):
                self.waits.append(timeout)
                return len(self.waits) > 2   # two passes, then stop

        self.watchdog.check_aliases = lambda: calls.append(1) or (_ for _ in ()).throw(RuntimeError("x"))
        stop = Stop()
        self.watchdog.run(stop)
        self.assertEqual((len(calls), stop.waits), (2, [30, 30, 30]))
        self.assertEqual(sum("Address watchdog error: x" in line for line in self.logs), 2)

    def test_state_is_ready_before_any_check(self):
        fresh = AliasWatchdog(dict, mock.Mock(), lambda _t: None)
        self.assertEqual((fresh._last_readd, fresh._failed, fresh.interval, fresh.readd_seconds), ({}, set(), 30, 600))


class MissingAliasesTests(unittest.TestCase):
    def test_missing_in_order_and_unreadable_is_unknown(self):
        with mock.patch("netutil.current_addresses", return_value=["10.0.0.67", "10.0.0.200"]):
            self.assertEqual(netutil.missing_aliases("en0", ["10.0.0.200", "10.0.0.202", "10.0.0.201"]),
                             ["10.0.0.202", "10.0.0.201"])
            self.assertEqual(netutil.missing_aliases("en0", []), [])
        with mock.patch("netutil.current_addresses", return_value=None):
            self.assertEqual(netutil.missing_aliases("en0", ["10.0.0.200"]), [])

    def test_current_addresses_parses_ifconfig_and_ip(self):
        ifconfig = "en0: flags=8863<UP>\n\tinet 10.0.0.67 netmask 0xffffff00 broadcast 10.0.0.255\n\tinet 10.0.0.200 netmask 0xffffffff\n\tinet6 fe80::1 prefixlen 64\n"
        ip_out = "2: eth0    inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0\n2: eth0    inet 10.0.0.9/32 scope global eth0\n"
        with mock.patch("netutil._win", return_value=None), mock.patch("netutil._linux", return_value=False), \
                mock.patch("netutil.subprocess.check_output", return_value=ifconfig):
            self.assertEqual(netutil.current_addresses("en0"), ["10.0.0.67", "10.0.0.200"])
        with mock.patch("netutil._win", return_value=None), mock.patch("netutil._linux", return_value=True), \
                mock.patch("netutil.subprocess.check_output", return_value=ip_out):
            self.assertEqual(netutil.current_addresses("eth0"), ["10.0.0.5", "10.0.0.9"])
        with mock.patch("netutil._win", return_value=None), mock.patch("netutil._linux", return_value=False), \
                mock.patch("netutil.subprocess.check_output", side_effect=FileNotFoundError):
            self.assertIsNone(netutil.current_addresses("en0"))
        with mock.patch("netutil._win", return_value=None), mock.patch("netutil._linux", return_value=True), \
                mock.patch("netutil.subprocess.check_output", side_effect=FileNotFoundError):
            self.assertIsNone(netutil.current_addresses("eth0"))
        self.assertIsNone(netutil.current_addresses("not an interface; rm -rf"))

    def test_windows_empty_listing_is_unknown(self):
        win = mock.Mock()
        win.interface_addresses.return_value = []
        with mock.patch("netutil._win", return_value=win):
            self.assertIsNone(netutil.current_addresses("Ethernet"))
        win.interface_addresses.return_value = ["10.0.0.5"]
        with mock.patch("netutil._win", return_value=win):
            self.assertEqual(netutil.current_addresses("Ethernet"), ["10.0.0.5"])


class CameraHooksTests(unittest.TestCase):
    """The real CameraRuntime offline / resume methods (no capture thread, servers are mocked)."""

    def make(self):
        rt = camera.CameraRuntime(dict(SPEC), lambda _t: None)
        rt.advertised_ip, rt.owns_alias, rt.alias_iface = "10.0.0.200", True, "en0"
        rt.state, rt.detail = "running", "10.0.0.200 (dedicated IP)"
        self.disc = mock.Mock()
        return rt

    def test_offline_closes_servers_sends_bye_and_resume_restores(self):
        rt = self.make()
        with mock.patch.object(rt, "_unserve") as unserve, mock.patch.object(rt, "_serve") as serve:
            self.assertTrue(rt.go_offline_for_address(self.disc, DETAIL_READDING))
            unserve.assert_called_once_with(self.disc)
            self.assertEqual((rt.state, rt.detail, rt.address_lost), ("error", DETAIL_READDING, True))
            self.assertFalse(rt.go_offline_for_address(self.disc, DETAIL_READDING))   # already offline: no second Bye
            rt.set_address_detail(DETAIL_REOPEN)
            self.assertEqual(rt.detail, DETAIL_REOPEN)
            self.assertTrue(rt.resume_after_address_lost(self.disc))
            serve.assert_called_once_with(self.disc)
            self.assertEqual((rt.state, rt.detail, rt.address_lost), ("running", "10.0.0.200 (dedicated IP)", False))
            self.assertFalse(rt.resume_after_address_lost(self.disc))

    def test_real_unserve_sends_discovery_bye(self):
        rt = self.make()
        rt.go_offline_for_address(self.disc, DETAIL_READDING)
        self.disc.remove.assert_called_once_with(rt)

    def test_failed_reopen_stays_offline_for_a_retry(self):
        rt = self.make()
        with mock.patch.object(rt, "_unserve"), mock.patch.object(rt, "_serve", side_effect=OSError("port busy")):
            rt.go_offline_for_address(self.disc, DETAIL_READDING)
            self.assertFalse(rt.resume_after_address_lost(self.disc))
            self.assertTrue(rt.address_lost)
            self.assertEqual(rt.state, "error")

    def test_stopped_camera_is_left_alone(self):
        rt = self.make()
        rt._stop.set()
        self.assertTrue(rt.stop_requested)
        with mock.patch.object(rt, "_unserve") as unserve:
            self.assertFalse(rt.go_offline_for_address(self.disc, DETAIL_READDING))
            unserve.assert_not_called()

    def test_start_clears_a_stale_lost_flag(self):
        rt = self.make()
        rt.address_lost = True
        with mock.patch("camera.threading.Thread"):
            rt.start(self.disc, "10.0.0.200", True, "en0")
        self.assertFalse(rt.address_lost)


if __name__ == "__main__":
    unittest.main()
