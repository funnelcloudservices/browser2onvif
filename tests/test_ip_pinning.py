#!/usr/bin/env python3
"""Dedicated IP pinning (assigned_ip in cameras.json) and per-source-type ONVIF Model names.
Drafted on aiserver (qwen2.5-coder:14b), reviewed. Runs anywhere: every network call is mocked."""
import json, os, sys, tempfile, types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
tmp = tempfile.mkdtemp(prefix="b2o-ippin-test-")
os.environ["HOME"] = tmp
sys.path[:0] = [ROOT]
import netutil, onvif_server, ui_server  # noqa: E402

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

PRIMARY = "192.168.50.67"


class Lan:
    """A fake LAN: which aliases this Mac already owns and which addresses answer ping."""
    def __init__(self, local=(), busy=(), add_ok=True):
        self.local, self.busy, self.add_ok, self.added, self.prompts = list(local), set(busy), add_ok, [], 0

    def patches(self):
        def candidates(primary, count, start_host=200, end_host=230):
            base = primary.rsplit(".", 1)[0]
            out = [f"{base}.{h}" for h in range(start_host, end_host + 1)
                   if f"{base}.{h}" != primary and f"{base}.{h}" not in self.busy and f"{base}.{h}" not in self.local]
            return out[:count]
        def add(iface, addresses, mask):
            self.prompts += 1
            if self.add_ok:
                self.local.extend(addresses); self.added.extend(addresses)
                return True, ""
            return False, "User canceled."
        return [mock.patch.object(netutil, "reusable_addresses", lambda iface, p, n, *a, **k: list(self.local)),
                mock.patch.object(netutil, "ip_in_use", lambda ip: ip in self.busy or ip in self.local),
                mock.patch.object(netutil, "candidate_addresses", candidates),
                mock.patch.object(netutil, "add_aliases", add),
                mock.patch.object(netutil, "address_is_local", lambda ip: ip in self.local),
                mock.patch.object(netutil, "subnet_mask", lambda iface: "255.255.255.0")]

    def allocate(self, specs, reserved=(), primary=PRIMARY):
        logs = []
        ps = self.patches()
        for p in ps: p.start()
        try:
            return netutil.allocate_dedicated("en0", primary, specs, reserved, logs.append), logs
        finally:
            for p in ps: p.stop()


def cam(cid, pin=None):
    spec = {"id": cid, "name": cid.upper()}
    if pin: spec["assigned_ip"] = pin
    return spec

print("== pinned_ip_valid")
ok(netutil.pinned_ip_valid("192.168.50.201", PRIMARY), "same /24 inside 200-230 is valid")
ok(not netutil.pinned_ip_valid("192.168.1.201", PRIMARY), "other subnet is invalid")
ok(not netutil.pinned_ip_valid("192.168.50.67", PRIMARY) and not netutil.pinned_ip_valid("192.168.50.199", PRIMARY)
   and not netutil.pinned_ip_valid("192.168.50.231", PRIMARY), "primary address / out of range rejected")
ok(not netutil.pinned_ip_valid("", PRIMARY) and not netutil.pinned_ip_valid(None, PRIMARY)
   and not netutil.pinned_ip_valid("192.168.50.2x1", PRIMARY), "empty / junk rejected")

print("== pins survive restarts and reordering")
lan = Lan(local=["192.168.50.200", "192.168.50.201", "192.168.50.202", "192.168.50.203"])
got, _ = lan.allocate([cam("weather", "192.168.50.202"), cam("airnav", "192.168.50.203")])
ok(got == {"weather": "192.168.50.202", "airnav": "192.168.50.203"}, "each camera keeps its pin even though .200/.201 are free aliases (the alpha.6 drift)")
got, _ = lan.allocate([cam("airnav", "192.168.50.203"), cam("weather", "192.168.50.202")])
ok(got == {"weather": "192.168.50.202", "airnav": "192.168.50.203"}, "reordered cameras keep their own pins")
ok(lan.prompts == 0, "pins already on this Mac need no admin prompt")
got, _ = lan.allocate([cam("airnav", "192.168.50.203")], reserved={"192.168.50.202"})
ok(got == {"airnav": "192.168.50.203"}, "starting one camera alone keeps its pin")

lan = Lan(local=[])   # after a reboot the aliases are gone
got, _ = lan.allocate([cam("weather", "192.168.50.202"), cam("airnav", "192.168.50.203")])
ok(got == {"weather": "192.168.50.202", "airnav": "192.168.50.203"} and lan.added == ["192.168.50.202", "192.168.50.203"],
   "after a reboot the pinned addresses are re-added (not .200/.201)")

print("== fresh allocation only when needed")
lan = Lan(local=[])
got, _ = lan.allocate([cam("a"), cam("b")])
ok(got == {"a": "192.168.50.200", "b": "192.168.50.201"}, "old cameras.json without assigned_ip still gets addresses")
lan = Lan(local=[])
got, logs = lan.allocate([cam("a", "192.168.1.200")])
ok(got == {"a": "192.168.50.200"} and any("not on this network" in l for l in logs), "subnet change re-allocates and logs why")
lan = Lan(local=[], busy={"192.168.50.202"})
got, logs = lan.allocate([cam("a", "192.168.50.202")])
ok(got == {"a": "192.168.50.200"} and any("in use by another device" in l for l in logs), "pin taken by another LAN host re-allocates")
lan = Lan(local=["192.168.50.200"])
got, _ = lan.allocate([cam("new")], reserved={"192.168.50.200"})
ok(got == {"new": "192.168.50.201"}, "another (stopped) camera's pin is never handed out, even when it is a local alias")
lan = Lan(local=[])
got, logs = lan.allocate([cam("a", "192.168.50.205"), cam("b", "192.168.50.205")])
ok(got["a"] == "192.168.50.205" and got["b"] != "192.168.50.205" and any("another camera" in l for l in logs), "duplicate pins: first keeps it, second moves")
lan = Lan(local=["192.168.50.210"])
got, _ = lan.allocate([cam("a")])
ok(got == {"a": "192.168.50.210"} and lan.prompts == 0, "an unpinned camera reuses a spare local alias before prompting")

print("== admin prompt canceled")
lan = Lan(local=[], add_ok=False)
got, logs = lan.allocate([cam("a", "192.168.50.202"), cam("b")])
ok(got == {} and any("not added" in l for l in logs), "canceled prompt: no assignment, clear log")

print("== controller persists pins in cameras.json")
ctl = types.SimpleNamespace(config={"cameras": [cam("weather"), cam("airnav", "192.168.50.203")]}, saved=0, runtimes={},
                            cameras=lambda: list(ctl.config["cameras"]))
ctl.save = lambda: setattr(ctl, "saved", ctl.saved + 1)
ok(ui_server.Controller.pin_addresses(ctl, {"weather": "192.168.50.202", "airnav": "192.168.50.203"}) and ctl.saved == 1
   and ctl.config["cameras"][0]["assigned_ip"] == "192.168.50.202", "new address saved as assigned_ip (one save)")
ok(not ui_server.Controller.pin_addresses(ctl, {"weather": "192.168.50.202"}) and ctl.saved == 1, "unchanged pins do not rewrite cameras.json")
ok(not ui_server.Controller.pin_addresses(ctl, {}) and ctl.config["cameras"][1]["assigned_ip"] == "192.168.50.203",
   "a failed start leaves existing pins untouched")
rt = types.SimpleNamespace(owns_alias=True, state="running", advertised_ip="192.168.50.209")
ctl.runtimes = {"other": rt}
ok(ui_server.Controller.reserved_addresses(ctl, {"weather"}) == {"192.168.50.203", "192.168.50.209"},
   "reserved = other cameras' pins + addresses running cameras own")
ok(ui_server.Controller.reserved_addresses(ctl, {"weather", "airnav"}) == {"192.168.50.209"}, "a starting camera's own pin is not reserved")

print("== per-source-type ONVIF Model")
for kind, model in (("webpage", "Webpage Camera"), ("window", "App Window Camera"), ("display", "Display Camera")):
    fake = types.SimpleNamespace(source_type=kind, serial="abc", mac="00:11:22:33:44:55")
    xml = onvif_server._device_info(fake)
    ok(f"<tds:Model>{model}</tds:Model>" in xml, f"{kind} -> {model}")
ok(onvif_server.model_name(types.SimpleNamespace()) == "Webpage Camera", "no source_type (old object) -> Webpage Camera")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
