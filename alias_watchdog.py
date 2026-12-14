"""Dedicated address watchdog.

Every camera with its own IP (an alias on en0 etc.) is only reachable while that address is really on its interface.
macOS can drop aliases during a network refresh (for example when Wi-Fi joins the same LAN): the app then keeps
running and advertising a dead address, and the NVR gets "host unreachable". This module notices that, takes the
affected camera offline cleanly (RTSP / ONVIF closed, WS-Discovery Bye sent: the same pattern as the Screen
Recording permission fix), re-adds the missing addresses with ONE existing netutil.add_aliases call (one admin
prompt), and brings each camera back by itself when its address returns.

Only the app's own camera addresses are ever added. cameras.json and every other network setting stay untouched.
"""

import time

import netutil

CHECK_SECONDS = 30            # how often the addresses are compared with what is on the interface
READD_MIN_SECONDS = 600       # at most one re-add (one admin prompt) per interface in this time
DETAIL_READDING = "Address lost \u2014 re-adding"
DETAIL_REOPEN = "Address lost \u2014 reopen app"


class AliasWatchdog:
    def __init__(self, get_runtimes, discovery, log, interval=CHECK_SECONDS, readd_seconds=READD_MIN_SECONDS,
                 clock=time.monotonic):
        """get_runtimes: callable returning {camera id: CameraRuntime}. All state is set up before run() is used."""
        self.get_runtimes = get_runtimes
        self.discovery = discovery
        self.log = log
        self.interval = interval
        self.readd_seconds = readd_seconds
        self.clock = clock
        self._last_readd = {}    # interface -> clock() of the last add_aliases attempt (success or not)
        self._failed = set()     # interfaces whose last re-add did not work

    def run(self, stop_event):
        """Thread body. Waits on the stop event (no sleeping), so shutdown is immediate."""
        while not stop_event.wait(self.interval):
            try:
                self.check_aliases()
            except Exception as error:   # never let the watchdog die
                self.log(f"Address watchdog error: {error}")

    def _watched(self):
        try:
            runtimes = list(self.get_runtimes().values())
        except RuntimeError:   # the dict changed while it was copied; the next pass catches up
            return {}
        groups = {}
        for rt in runtimes:
            if not (rt.owns_alias and rt.alias_iface and rt.advertised_ip) or rt.stop_requested:
                continue
            if rt.state in ("starting", "running") or rt.address_lost:
                groups.setdefault(rt.alias_iface, []).append(rt)
        return groups

    def check_aliases(self):
        """One pass over every interface that carries camera addresses. Tests call this directly."""
        for iface, group in self._watched().items():
            try:
                self._check_interface(iface, group)
            except Exception as error:   # one interface must not stop the others
                self.log(f"Address watchdog could not check {iface}: {error}")

    def _check_interface(self, iface, group):
        missing = set(netutil.missing_aliases(iface, [rt.advertised_ip for rt in group]))

        for rt in group:
            if rt.advertised_ip in missing and not rt.address_lost:
                self.log(f"Dedicated address {rt.advertised_ip} for {rt.name} disappeared from {iface}")
                rt.go_offline_for_address(self.discovery, DETAIL_READDING)

        attempted = False
        if missing:
            last = self._last_readd.get(iface)
            if last is None or self.clock() - last >= self.readd_seconds:
                attempted = True
                self._last_readd[iface] = self.clock()   # recorded first: a long admin prompt cannot cause a second one
                addresses = sorted(missing)
                ok, message = netutil.add_aliases(iface, addresses, netutil.subnet_mask(iface))
                if ok:
                    self._failed.discard(iface)
                    self.log(f"Re-added dedicated addresses {', '.join(addresses)} on {iface}.")
                else:
                    self._failed.add(iface)
                    self.log(f"Could not re-add dedicated addresses {', '.join(addresses)} to {iface} ({message}). "
                             f"Trying again in {max(1, self.readd_seconds // 60)} minutes.")
                missing = set(netutil.missing_aliases(iface, [rt.advertised_ip for rt in group]))

        for rt in group:
            if not rt.address_lost:
                continue
            if rt.advertised_ip in missing:
                reopen = iface in self._failed or not attempted and iface in self._last_readd
                rt.set_address_detail(DETAIL_REOPEN if reopen else DETAIL_READDING)
            else:
                self.log(f"Dedicated address {rt.advertised_ip} for {rt.name} is back on {iface}; bringing the camera online")
                if rt.resume_after_address_lost(self.discovery):
                    self.log(f"{rt.name} is online again at {rt.advertised_ip}.")
